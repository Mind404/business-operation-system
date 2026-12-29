# -*- coding: utf-8 -*-
"""平台邮件提醒：只做“工作台有新待办”的一次性入口提醒。

设计口径（与产品确认一致）：
- 触发源只有一个：用户工作台出现“此前没提醒过的新待办”；
- 同一个人每天最多 1 封；同一待办只提醒 1 次，发过就不再发；
- 不做逾期催办、不做摘要、不做评论/@ 提醒、不逐条罗列任务；
- 邮件正文只有新待办数量和“登录工作台查看”的链接；
- 全局保留每分钟/每天保险丝，避免把公司内网邮件系统打崩。

实现方式：
- SQLite outbox 队列（不引入 Celery/Redis）；
- 后台线程每 60 秒扫描一次启用邮箱的用户，调用平台已有的
  plugin_system.collect_my_todos() 得到待办，按 todo_key 去重；
- 发送线程走同一个后台循环，按配置限流、重试、熔断。
"""
from __future__ import annotations

try:
    from timeutil import now_str as _bos_now
    from timeutil import today_str as _bos_today
    from timeutil import fmt as bos_fmt
    from timeutil import TS as BOS_TS
except ImportError:
    from app.timeutil import now_str as _bos_now, today_str as _bos_today, fmt as bos_fmt, TS as BOS_TS

import base64
import hashlib
import html as html_lib
import os
import re
import smtplib
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr

EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')

DEFAULTS = {
    'enabled': 0,
    'smtp_host': '',
    'smtp_port': 25,
    'security': 'none',          # none / starttls / ssl
    'smtp_user': '',
    'smtp_password': '',
    'sender_name': '业务高效运转系统',
    'sender_email': '',
    'reply_to': '',
    'base_url': 'http://127.0.0.1:5000',
    'max_per_minute': 5,
    'max_per_day': 100,
    'max_per_user_per_day': 1,
    'merge_minutes': 30,
    'test_mode': 1,
    'test_recipient': '',
    'last_error': '',
    'last_success_at': '',
    'consecutive_failures': 0,
    'updated_at': '',
}

_SCHEMA_SETTINGS = '''
CREATE TABLE IF NOT EXISTS email_settings (
    id INTEGER PRIMARY KEY,
    enabled INTEGER DEFAULT 0,
    smtp_host TEXT DEFAULT '',
    smtp_port INTEGER DEFAULT 25,
    security TEXT DEFAULT 'none',
    smtp_user TEXT DEFAULT '',
    smtp_password TEXT DEFAULT '',
    sender_name TEXT DEFAULT '业务高效运转系统',
    sender_email TEXT DEFAULT '',
    reply_to TEXT DEFAULT '',
    base_url TEXT DEFAULT 'http://127.0.0.1:5000',
    max_per_minute INTEGER DEFAULT 5,
    max_per_day INTEGER DEFAULT 100,
    max_per_user_per_day INTEGER DEFAULT 1,
    merge_minutes INTEGER DEFAULT 10,
    test_mode INTEGER DEFAULT 1,
    test_recipient TEXT DEFAULT '',
    last_error TEXT DEFAULT '',
    last_success_at TEXT DEFAULT '',
    consecutive_failures INTEGER DEFAULT 0,
    updated_at TEXT DEFAULT ''
)
'''

_SCHEMA_OUTBOX = '''
CREATE TABLE IF NOT EXISTS email_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER DEFAULT 0,
    to_email TEXT DEFAULT '',
    subject TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    attempts INTEGER DEFAULT 0,
    item_count INTEGER DEFAULT 0,
    is_test INTEGER DEFAULT 0,
    due_at TEXT DEFAULT '',
    next_at TEXT DEFAULT '',
    created_at TEXT DEFAULT '',
    sent_at TEXT DEFAULT '',
    error TEXT DEFAULT ''
)
'''

_SCHEMA_TODOS = '''
CREATE TABLE IF NOT EXISTS email_sent_todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER DEFAULT 0,
    todo_key TEXT DEFAULT '',
    outbox_id INTEGER DEFAULT 0,
    status TEXT DEFAULT 'queued',
    created_at TEXT DEFAULT '',
    sent_at TEXT DEFAULT ''
)
'''


def _now():
    return _bos_now()


def _today():
    return datetime.now().strftime('%Y-%m-%d')


def _db_path(app=None):
    if app is not None:
        return app.config['DATABASE']
    from flask import current_app
    return current_app.config['DATABASE']


def _connect(app=None):
    con = sqlite3.connect(_db_path(app), timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def ensure_tables(db=None):
    """幂等建表；兼容已经存在但缺列的历史库。"""
    own = db is None
    con = db or _connect()
    try:
        con.execute(_SCHEMA_SETTINGS)
        con.execute(_SCHEMA_OUTBOX)
        con.execute(_SCHEMA_TODOS)
        con.execute('CREATE INDEX IF NOT EXISTS idx_email_outbox_status '
                    'ON email_outbox(status, due_at, next_at)')
        con.execute('CREATE INDEX IF NOT EXISTS idx_email_outbox_user '
                    'ON email_outbox(user_id, sent_at)')
        con.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_email_todo_user '
                    'ON email_sent_todos(user_id, todo_key)')
        con.execute('CREATE INDEX IF NOT EXISTS idx_email_todo_outbox '
                    'ON email_sent_todos(outbox_id)')
        # 旧表补列，避免升级时因字段缺失直接报错
        for table, cols in (
            ('email_settings', [
                ('last_error', "TEXT DEFAULT ''"),
                ('last_success_at', "TEXT DEFAULT ''"),
                ('consecutive_failures', 'INTEGER DEFAULT 0'),
            ]),
        ):
            existing = {r[1] for r in con.execute('PRAGMA table_info(%s)' % table).fetchall()}
            for col, ddl in cols:
                if col not in existing:
                    con.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, col, ddl))
        # 默认配置行
        row = con.execute('SELECT id FROM email_settings WHERE id=1').fetchone()
        if not row:
            con.execute(
                'INSERT INTO email_settings (id, enabled, smtp_host, smtp_port, security, '
                'smtp_user, smtp_password, sender_name, sender_email, reply_to, base_url, '
                'max_per_minute, max_per_day, max_per_user_per_day, merge_minutes, '
                'test_mode, test_recipient, last_error, last_success_at, '
                'consecutive_failures, updated_at) '
                'VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (DEFAULTS['enabled'], DEFAULTS['smtp_host'], DEFAULTS['smtp_port'],
                 DEFAULTS['security'], DEFAULTS['smtp_user'], '',
                 DEFAULTS['sender_name'], DEFAULTS['sender_email'], DEFAULTS['reply_to'],
                 DEFAULTS['base_url'], DEFAULTS['max_per_minute'], DEFAULTS['max_per_day'],
                 DEFAULTS['max_per_user_per_day'], DEFAULTS['merge_minutes'],
                 DEFAULTS['test_mode'], DEFAULTS['test_recipient'], '', '', 0, _now()))
        con.commit()
    finally:
        if own:
            con.close()


def _secret_bytes():
    try:
        from flask import current_app
        secret = str(current_app.config.get('SECRET_KEY') or '')
    except Exception:
        secret = ''
    return hashlib.sha256(('email-service:' + secret).encode('utf-8')).digest()


def _xor(data, key):
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))


def encrypt_secret(text):
    text = (text or '').strip()
    if not text:
        return ''
    key = _secret_bytes()
    return 'x1:' + base64.b64encode(_xor(text.encode('utf-8'), key)).decode('ascii')


def decrypt_secret(token):
    token = (token or '').strip()
    if not token:
        return ''
    if not token.startswith('x1:'):
        # 兼容误存的明文；保存时会自动转成 x1 格式
        return token
    try:
        raw = base64.b64decode(token[3:].encode('ascii'))
        return _xor(raw, _secret_bytes()).decode('utf-8')
    except Exception:
        return ''


def get_settings(db=None):
    own = db is None
    con = db or _connect()
    try:
        ensure_tables(con)
        row = con.execute('SELECT * FROM email_settings WHERE id=1').fetchone()
        data = dict(DEFAULTS)
        if row:
            data.update({k: row[k] for k in row.keys()})
        # 给 UI 一个“是否已存密码”的标记，不把密文送到前端
        data['has_password'] = bool(decrypt_secret(data.get('smtp_password') or ''))
        data['smtp_password_plain'] = decrypt_secret(data.get('smtp_password') or '')
        data['smtp_password'] = ''
        return data
    finally:
        if own:
            con.close()


def save_settings(data, db=None):
    """保存配置。空密码表示保持原密码；前端传“••••••”也保持原值。"""
    own = db is None
    con = db or _connect()
    try:
        ensure_tables(con)
        old = con.execute('SELECT * FROM email_settings WHERE id=1').fetchone()
        old_pwd = old['smtp_password'] if old else ''
        password_in = (data.get('smtp_password') or '').strip()
        if password_in in ('', '••••••', '********'):
            password_enc = old_pwd
        else:
            password_enc = encrypt_secret(password_in)

        def _int(name, default, lo, hi):
            try:
                v = int(data.get(name, default))
            except Exception:
                v = default
            return max(lo, min(hi, v))

        security = (data.get('security') or 'none').strip().lower()
        if security not in ('none', 'starttls', 'ssl'):
            security = 'none'
        base_url = (data.get('base_url') or '').strip().rstrip('/')
        if not base_url:
            base_url = DEFAULTS['base_url']
        # 只允许 http/https，防止配置页变成开放重定向/注入入口
        if not (base_url.startswith('http://') or base_url.startswith('https://')):
            base_url = DEFAULTS['base_url']
        con.execute(
            'UPDATE email_settings SET enabled=?, smtp_host=?, smtp_port=?, security=?, '
            'smtp_user=?, smtp_password=?, sender_name=?, sender_email=?, reply_to=?, '
            'base_url=?, max_per_minute=?, max_per_day=?, max_per_user_per_day=?, '
            'merge_minutes=?, test_mode=?, test_recipient=?, updated_at=? WHERE id=1',
            (1 if data.get('enabled') else 0,
             (data.get('smtp_host') or '').strip(),
             _int('smtp_port', DEFAULTS['smtp_port'], 1, 65535),
             security,
             (data.get('smtp_user') or '').strip(),
             password_enc,
             (data.get('sender_name') or '').strip() or DEFAULTS['sender_name'],
             (data.get('sender_email') or '').strip(),
             (data.get('reply_to') or '').strip(),
             base_url,
             _int('max_per_minute', DEFAULTS['max_per_minute'], 1, 60),
             _int('max_per_day', DEFAULTS['max_per_day'], 1, 500),
             _int('max_per_user_per_day', DEFAULTS['max_per_user_per_day'], 1, 10),
             _int('merge_minutes', DEFAULTS['merge_minutes'], 0, 1440),
             1 if data.get('test_mode') else 0,
             (data.get('test_recipient') or '').strip(),
             _now()))
        con.commit()
        return get_settings(con)
    finally:
        if own:
            con.close()


def _safe_recipient(value):
    value = (value or '').strip()
    return value if EMAIL_RE.match(value) else ''


def _send_one(settings, to_email, subject, text, html_body=None, is_test=False):
    """同步发一封邮件。返回 (ok, error)。"""
    if not is_test and not settings.get('enabled'):
        return False, '邮件通知未启用'
    if not settings.get('smtp_host'):
        return False, '未配置 SMTP 服务器'
    if not settings.get('sender_email'):
        return False, '未配置发件邮箱'
    recipient = _safe_recipient(to_email)
    if not recipient:
        return False, '收件邮箱为空或格式不正确'
    if settings.get('test_mode') and not is_test:
        test_to = _safe_recipient(settings.get('test_recipient'))
        if not test_to:
            return False, '测试模式已开启，但未配置测试收件人'
        recipient = test_to
        subject = '[测试] ' + subject
    try:
        port = int(settings.get('smtp_port') or 25)
    except Exception:
        port = 25
    security = (settings.get('security') or 'none').lower()
    password = decrypt_secret(settings.get('smtp_password') or '')
    try:
        msg = EmailMessage()
        msg['Subject'] = subject
        msg['From'] = formataddr((settings.get('sender_name') or '业务高效运转系统',
                                  settings.get('sender_email') or ''))
        msg['To'] = recipient
        if settings.get('reply_to'):
            msg['Reply-To'] = settings['reply_to']
        msg.set_content(text)
        if html_body:
            msg.add_alternative(html_body, subtype='html')
        if security == 'ssl':
            server = smtplib.SMTP_SSL(settings['smtp_host'], port, timeout=12)
        else:
            server = smtplib.SMTP(settings['smtp_host'], port, timeout=12)
        try:
            server.ehlo()
            if security == 'starttls':
                server.starttls()
                server.ehlo()
            if settings.get('smtp_user'):
                server.login(settings['smtp_user'], password)
            server.send_message(msg)
        finally:
            try:
                server.quit()
            except Exception:
                pass
        return True, ''
    except Exception as e:
        # 不把 stack / 凭据带进页面，只留一句可执行的原因
        return False, str(e)[:240]


def _body_for(count, base_url):
    link = (base_url or DEFAULTS['base_url']).rstrip('/') + '/#my-todos'
    text = (
        '你有 %d 项新待办。\n\n'
        '请登录工作台查看：%s\n\n'
        '本邮件只提醒一次；同一项待办不会重复发送，逾期也不再催办。\n'
        '审批、修改和提交仍在系统内完成。\n' % (count, link)
    )
    html_body = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',sans-serif;'
        'max-width:560px;line-height:1.75;color:#1f2937;">'
        '<p style="font-size:15px;margin:0 0 14px;">你有 <b style="color:#2455d6;">%d</b> 项新待办。</p>'
        '<p style="margin:0 0 18px;">'
        '<a href="%s" style="display:inline-block;background:#2455d6;color:#fff;'
        'text-decoration:none;padding:10px 18px;border-radius:8px;">登录工作台查看</a>'
        '</p>'
        '<p style="font-size:12px;color:#6b7280;margin:0;">'
        '本邮件只提醒一次；同一项待办不会重复发送，逾期也不再催办。审批、修改和提交仍在系统内完成。'
        '</p></div>' % (count, html_lib.escape(link))
    )
    return text, html_body


def _insert_test_log(con, to_email, status, error=''):
    con.execute(
        'INSERT INTO email_outbox (user_id, to_email, subject, status, attempts, item_count, '
        'is_test, due_at, next_at, created_at, sent_at, error) VALUES (0,?,?,?,?,?,1,?,?,?,?,?)',
        (to_email, '[测试] 业务系统邮件配置测试', status, 1 if status == 'sent' else 0,
         0, _now(), _now(), _now(), _now() if status == 'sent' else '', error))
    con.commit()


def send_test(to_email=None):
    settings = get_settings()
    recipient = _safe_recipient(to_email) or _safe_recipient(settings.get('test_recipient'))
    if not recipient:
        return False, '请填写测试收件邮箱'
    subject = '业务系统邮件配置测试'
    text, html_body = _body_for(1, settings.get('base_url'))
    text = '这是一封测试邮件，用来确认内网 SMTP 发信链路是否正常。\n\n' + text
    ok, err = _send_one(settings, recipient, subject, text, html_body, is_test=True)
    con = _connect()
    try:
        _insert_test_log(con, recipient, 'sent' if ok else 'failed', err)
        if ok:
            con.execute('UPDATE email_settings SET last_error=?, last_success_at=?, '
                        'consecutive_failures=0 WHERE id=1', ('', _now()))
        else:
            con.execute('UPDATE email_settings SET last_error=? WHERE id=1', (err,))
        con.commit()
    finally:
        con.close()
    return ok, err


def _todo_key(plugin_id, item):
    ident = item.get('id')
    if ident is None or ident == '':
        ident = item.get('url') or item.get('title') or ''
    return ('%s:%s' % (plugin_id or 'unknown', str(ident)))[:300]


def _user_sent_today(con, user_id):
    row = con.execute(
        "SELECT COUNT(*) AS c FROM email_outbox WHERE user_id=? AND status='sent' "
        "AND is_test=0 AND substr(sent_at,1,10)=?", (user_id, _today())).fetchone()
    return int(row['c'] if row else 0)


def _enqueue_for_user(con, settings, user, items):
    """把一个用户的新待办收进一张 outbox；返回 (enqueued, suppressed)."""
    uid = int(user['id'])
    email = _safe_recipient(user['email'])
    if not email:
        return 0, 0
    # 先看今天是否已经发过：发过就不再发，后续新待办只进站内待办
    if _user_sent_today(con, uid) >= int(settings.get('max_per_user_per_day') or 1):
        keys = [_todo_key(it.get('plugin_id'), it) for it in items]
        for key in keys:
            con.execute(
                'INSERT OR IGNORE INTO email_sent_todos '
                '(user_id, todo_key, outbox_id, status, created_at, sent_at) '
                'VALUES (?,?,0,?,?,?)', (uid, key, 'suppressed', _now(), _now()))
        return 0, len(keys)

    merge_minutes = max(0, int(settings.get('merge_minutes') or 0))
    pending = con.execute(
        "SELECT * FROM email_outbox WHERE user_id=? AND status='pending' "
        "AND is_test=0 ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    if pending:
        outbox_id = pending['id']
        # 已过合并窗口的旧队列不再合并，另起一封（仍受每日 1 封约束）
        created = str(pending['created_at'] or '')
        try:
            age_ok = datetime.now() - datetime.strptime(created, '%Y-%m-%d %H:%M:%S') <= timedelta(minutes=merge_minutes)
        except Exception:
            age_ok = True
        if not age_ok:
            pending = None
    if not pending:
        due = (datetime.now() + timedelta(minutes=merge_minutes)).strftime('%Y-%m-%d %H:%M:%S')
        cur = con.execute(
            'INSERT INTO email_outbox (user_id, to_email, subject, status, attempts, '
            'item_count, is_test, due_at, next_at, created_at, sent_at, error) '
            'VALUES (?,?,?,?,0,0,0,?,?,?,?,?)',
            (uid, email, '业务系统：你有新待办', 'pending', due, due, _now(), '', ''))
        outbox_id = cur.lastrowid

    added = 0
    for it in items:
        key = _todo_key(it.get('plugin_id'), it)
        try:
            con.execute(
                'INSERT INTO email_sent_todos '
                '(user_id, todo_key, outbox_id, status, created_at, sent_at) '
                'VALUES (?,?,?,?,?,?)', (uid, key, outbox_id, 'queued', _now(), ''))
            added += 1
        except sqlite3.IntegrityError:
            continue
    if added:
        con.execute(
            "UPDATE email_outbox SET item_count=(SELECT COUNT(*) FROM email_sent_todos "
            "WHERE outbox_id=? AND status='queued'), to_email=?, "
            "due_at=CASE WHEN due_at='' THEN ? ELSE due_at END, next_at=CASE WHEN next_at='' THEN ? ELSE next_at END "
            "WHERE id=?", (outbox_id, email, _now(), _now(), outbox_id))
    else:
        # 没有新增任何待办时，别留空队列
        con.execute("DELETE FROM email_outbox WHERE id=? AND item_count=0", (outbox_id,))
    return added, 0


def scan_and_enqueue(app=None, db=None, force=False):
    """扫描所有启用邮箱的用户，把“没提醒过的待办”放进 outbox。

    返回 {'users': n, 'enqueued': n, 'suppressed': n, 'skipped': reason}
    """
    settings = get_settings(db)
    result = {'users': 0, 'enqueued': 0, 'suppressed': 0, 'skipped': ''}
    if not settings.get('enabled') and not force:
        result['skipped'] = '邮件通知未启用'
        return result
    if not settings.get('smtp_host') or not settings.get('sender_email'):
        result['skipped'] = 'SMTP 服务器或发件邮箱未配置'
        return result

    own = db is None
    con = db or _connect(app)
    try:
        users = con.execute(
            "SELECT id, username, display_name, role, department, COALESCE(email,'') AS email "
            "FROM users WHERE is_active=1 AND COALESCE(deleted,0)=0 AND role<>'guest' "
            "AND COALESCE(email,'')<>'' ORDER BY id").fetchall()
        result['users'] = len(users)
        # 延迟导入，避免 app 启动时循环导入
        import plugin_system
        from flask import session

        for user in users:
            # 队列保险丝：待发队列超过 100 条时暂停入队，下一轮再继续，避免一次性堆爆
            if con.execute("SELECT COUNT(*) c FROM email_outbox WHERE status='pending'").fetchone()['c'] >= 100:
                result['skipped'] = '待发队列已达 100 条，本轮暂停入队'
                break
            try:
                if app is not None:
                    ctx = app.test_request_context('/')
                else:
                    from flask import current_app
                    ctx = current_app.test_request_context('/')
                with ctx:
                    session['user_id'] = user['id']
                    session['user_name'] = user['display_name'] or user['username']
                    session['user_role'] = user['role']
                    session['username'] = user['username']
                    session['department'] = user['department'] or ''
                    groups = plugin_system.collect_my_todos(con, user['username'])
                    items = []
                    for g in groups or []:
                        pid = g.get('plugin_id') or ''
                        for it in g.get('items') or []:
                            if not isinstance(it, dict):
                                continue
                            it = dict(it)
                            it['plugin_id'] = pid
                            it['plugin_name'] = g.get('plugin_name') or pid
                            items.append(it)
            except Exception as e:
                # 单个用户扫描失败不影响其他用户
                result['skipped'] = '部分用户扫描失败：%s' % str(e)[:120]
                continue
            if not items:
                continue
            keys = [_todo_key(it.get('plugin_id'), it) for it in items]
            existing = set()
            if keys:
                # 分批 IN，避免 SQL 变量上限
                for i in range(0, len(keys), 80):
                    chunk = keys[i:i + 80]
                    rows = con.execute(
                        'SELECT todo_key FROM email_sent_todos WHERE user_id=? AND todo_key IN (%s)'
                        % ','.join('?' * len(chunk)), [int(user['id'])] + chunk).fetchall()
                    existing.update(r['todo_key'] for r in rows)
            new_items = [it for it, key in zip(items, keys) if key not in existing]
            if not new_items:
                continue
            added, suppressed = _enqueue_for_user(con, settings, user, new_items)
            con.commit()
            result['enqueued'] += added
            result['suppressed'] += suppressed
    finally:
        if own:
            con.close()
    return result


def queue_stats(db=None):
    own = db is None
    con = db or _connect()
    try:
        ensure_tables(con)
        pending = con.execute("SELECT COUNT(*) c FROM email_outbox WHERE status='pending'").fetchone()['c']
        sent_today = con.execute(
            "SELECT COUNT(*) c FROM email_outbox WHERE status='sent' AND is_test=0 "
            "AND substr(sent_at,1,10)=?", (_today(),)).fetchone()['c']
        failed = con.execute(
            "SELECT COUNT(*) c FROM email_outbox WHERE status='failed' AND is_test=0").fetchone()['c']
        last = con.execute(
            "SELECT * FROM email_outbox WHERE is_test=0 ORDER BY id DESC LIMIT 1").fetchone()
        recent = con.execute(
            "SELECT * FROM email_outbox ORDER BY id DESC LIMIT 20").fetchall()
        settings = con.execute('SELECT * FROM email_settings WHERE id=1').fetchone()
        return {
            'pending': int(pending or 0),
            'sent_today': int(sent_today or 0),
            'failed': int(failed or 0),
            'last': dict(last) if last else None,
            'recent': [dict(r) for r in recent],
            'last_error': (settings['last_error'] if settings else '') or '',
            'last_success_at': (settings['last_success_at'] if settings else '') or '',
            'consecutive_failures': int((settings['consecutive_failures'] if settings else 0) or 0),
        }
    finally:
        if own:
            con.close()


_send_lock = threading.Lock()


def process_queue(app=None, db=None, limit=20):
    """发送到期的 outbox。返回 {'sent': n, 'failed': n, 'skipped': n}。

    后台线程和“立即扫描”按钮可能同时触发；原来两条线程会捞到同一封 pending
    邮件并各发一次。这里用进程内非阻塞锁把发送串行化，抢不到就直接跳过。
    """
    if not _send_lock.acquire(blocking=False):
        return {'sent': 0, 'failed': 0, 'skipped': 1, 'reason': '另一个发送任务正在执行'}
    try:
        return _process_queue_locked(app=app, db=db, limit=limit)
    finally:
        _send_lock.release()


def _process_queue_locked(app=None, db=None, limit=20):
    settings = get_settings(db)
    result = {'sent': 0, 'failed': 0, 'skipped': 0}
    if not settings.get('enabled'):
        result['skipped'] = 1
        return result
    own = db is None
    con = db or _connect(app)
    fail_count = 0
    try:
        for _ in range(max(1, min(limit, 50))):
            max_minute = int(settings.get('max_per_minute') or 5)
            max_day = int(settings.get('max_per_day') or 100)
            minute_count = con.execute(
                "SELECT COUNT(*) c FROM email_outbox WHERE status='sent' AND is_test=0 "
                "AND sent_at>=?", ((datetime.now() - timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M:%S'),)
            ).fetchone()['c']
            day_count = con.execute(
                "SELECT COUNT(*) c FROM email_outbox WHERE status='sent' AND is_test=0 "
                "AND substr(sent_at,1,10)=?", (_today(),)).fetchone()['c']
            if int(minute_count or 0) >= max_minute or int(day_count or 0) >= max_day:
                result['skipped'] = 1
                break
            row = con.execute(
                "SELECT * FROM email_outbox WHERE status='pending' AND due_at<>'' "
                "AND due_at<=? AND is_test=0 ORDER BY due_at ASC, id ASC LIMIT 1",
                (_now(),)).fetchone()
            if not row:
                break
            uid = int(row['user_id'] or 0)
            if _user_sent_today(con, uid) >= int(settings.get('max_per_user_per_day') or 1):
                con.execute("UPDATE email_outbox SET status='skipped', error=? WHERE id=?",
                            ('该用户今日已达提醒上限', row['id']))
                con.execute("UPDATE email_sent_todos SET status='suppressed', sent_at=? "
                            "WHERE outbox_id=?", (_now(), row['id']))
                con.commit()
                result['skipped'] += 1
                continue
            count = con.execute(
                "SELECT COUNT(*) c FROM email_sent_todos WHERE outbox_id=? AND status='queued'",
                (row['id'],)).fetchone()['c']
            if int(count or 0) <= 0:
                con.execute("UPDATE email_outbox SET status='skipped', error=? WHERE id=?",
                            ('没有待发待办', row['id']))
                con.commit()
                result['skipped'] += 1
                continue
            count = int(count)
            text, html_body = _body_for(count, settings.get('base_url'))
            subject = '业务系统：你有 %d 项新待办' % count
            ok, err = _send_one(settings, row['to_email'], subject, text, html_body)
            if ok:
                con.execute(
                    "UPDATE email_outbox SET status='sent', sent_at=?, item_count=?, error='' WHERE id=?",
                    (_now(), count, row['id']))
                con.execute("UPDATE email_sent_todos SET status='sent', sent_at=? "
                            "WHERE outbox_id=?", (_now(), row['id']))
                con.execute('UPDATE email_settings SET last_error=?, last_success_at=?, '
                            'consecutive_failures=0 WHERE id=1', ('', _now()))
                con.commit()
                result['sent'] += 1
                fail_count = 0
            else:
                fail_count += 1
                attempts = int(row['attempts'] or 0) + 1
                if attempts >= 3:
                    con.execute("UPDATE email_outbox SET status='failed', attempts=?, error=?, "
                                "sent_at='' WHERE id=?", (attempts, err, row['id']))
                    con.execute("UPDATE email_sent_todos SET status='failed' WHERE outbox_id=?",
                                (row['id'],))
                else:
                    nxt = (datetime.now() + timedelta(minutes=(1 if attempts == 1 else 5))
                           ).strftime('%Y-%m-%d %H:%M:%S')
                    con.execute("UPDATE email_outbox SET status='pending', attempts=?, error=?, "
                                "next_at=?, due_at=? WHERE id=?", (attempts, err, nxt, nxt, row['id']))
                con.execute('UPDATE email_settings SET last_error=?, '
                            'consecutive_failures=consecutive_failures+1 WHERE id=1', (err,))
                con.commit()
                result['failed'] += 1
                # 连续 5 次失败熔断：跨扫描轮次累计，不因单轮结束而清零
                cf = con.execute('SELECT consecutive_failures FROM email_settings WHERE id=1').fetchone()['consecutive_failures']
                if int(cf or 0) >= 5:
                    con.execute("UPDATE email_settings SET enabled=0, last_error=? WHERE id=1",
                                ('连续 5 次发送失败，已自动暂停邮件通知；请检查 SMTP 配置后重新启用',))
                    con.commit()
                    result['skipped'] = 1
                    break
        # 如果 last_error 为空但最近成功过，保持干净
        if result['sent']:
            con.execute("UPDATE email_settings SET last_error='' WHERE id=1")
            con.commit()
    finally:
        if own:
            con.close()
    return result


_worker_started = False
_worker_lock = threading.Lock()


def start_worker(app, interval=60):
    """启动后台扫描/发送线程；多次调用只启动一次。"""
    global _worker_started
    with _worker_lock:
        if _worker_started:
            return False
        _worker_started = True
    # v17.9.49.0：多进程只让一个进程发邮件，避免同一封提醒被发 2~4 次、也少抢一份写锁
    try:
        import bg_leader
        if not bg_leader.acquire('email_worker'):
            with _worker_lock:
                _worker_started = False
            return False
    except Exception:
        pass

    def _loop():
        # 启动先等 10 秒，避免和首次请求/数据库初始化抢锁
        time.sleep(10)
        while True:
            try:
                with app.app_context():
                    scan_and_enqueue(app)
                    process_queue(app)
            except Exception as e:
                try:
                    print('[email] worker error: %s' % e)
                except Exception:
                    pass
            time.sleep(max(15, int(interval or 60)))

    t = threading.Thread(target=_loop, name='platform-email-worker', daemon=True)
    t.start()
    return True
