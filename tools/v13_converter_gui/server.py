# -*- coding: utf-8 -*-
"""V13 转换器图形版：选择旧版大目录和新版 app 目录，自动识别并写入新库。"""
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import webbrowser
from datetime import datetime
from glob import glob
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse, parse_qs

ROOT = os.path.dirname(os.path.abspath(__file__))
CONVERTER = os.path.join(ROOT, 'converter', 'convert_v13_wbs_users.py')
TEMPLATE_DB = os.path.join(ROOT, 'template', 'business_template.db')
UI_FILE = os.path.join(ROOT, 'ui.html')
LOG_FILE = os.path.join(ROOT, '运行日志.txt')
TOKEN = secrets.token_urlsafe(18)
JOBS = {}
JOBS_LOCK = threading.Lock()
LAST_ACTIVE = time.time()
REQUIRED_TABLES = {'users', 'wbs_projects', 'wbs_tasks'}


def log(msg):
    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write('[%s] %s\n' % (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg))
    except Exception:
        pass


def json_body(handler):
    length = int(handler.headers.get('Content-Length') or 0)
    raw = handler.rfile.read(length) if length else b'{}'
    return json.loads(raw.decode('utf-8') or '{}')


def clean_path(value):
    value = str(value or '').strip().strip('"').strip("'")
    return os.path.abspath(os.path.expanduser(value)) if value else ''


def validate_template():
    if not os.path.isfile(TEMPLATE_DB):
        raise ValueError('工具缺少空白库模板 template\\business_template.db，请重新解压完整压缩包。')
    con = sqlite3.connect(TEMPLATE_DB)
    try:
        con.execute('PRAGMA query_only = ON')
        have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = REQUIRED_TABLES - have
        if missing:
            raise ValueError('空白库模板缺少表：%s' % ', '.join(sorted(missing)))
        if con.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('空白库模板完整性校验失败，请重新解压压缩包。')
        for table in REQUIRED_TABLES:
            if con.execute('SELECT COUNT(*) FROM "%s"' % table).fetchone()[0]:
                raise ValueError('空白库模板不是空的（%s 表有数据），请重新解压压缩包。' % table)
    finally:
        con.close()


def db_has_tables(db_path):
    try:
        con = sqlite3.connect(db_path)
        try:
            con.execute('PRAGMA query_only = ON')
            have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            return REQUIRED_TABLES.issubset(have)
        finally:
            con.close()
    except Exception:
        return False


def find_source_db(root):
    """从旧版大目录中找 app/business.db，避免误选备份库。"""
    root = clean_path(root)
    if not root:
        raise ValueError('请选择旧版最外层的大目录')
    if os.path.isfile(root):
        if not root.lower().endswith('.db') or not db_has_tables(root):
            raise ValueError('选的不是可迁移的 V13 business.db')
        return root
    if not os.path.isdir(root):
        raise ValueError('旧版大目录不存在：%s' % root)

    candidates = []
    for rel in ('app/business.db', 'business.db'):
        p = os.path.join(root, rel)
        if os.path.isfile(p) and db_has_tables(p):
            candidates.append(p)
    if not candidates:
        skip = {'backups', 'backup', '.git', '__pycache__', 'python', 'node_modules', 'static', 'templates'}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d.lower() not in skip]
            for name in filenames:
                if name.lower() != 'business.db':
                    continue
                p = os.path.join(dirpath, name)
                if p in candidates or not db_has_tables(p):
                    continue
                candidates.append(p)
    if not candidates:
        raise ValueError('旧版大目录里没有找到可迁移的 business.db。请确认选的是旧包最外层目录，里面有 app\\business.db。')
    if len(candidates) > 1:
        shown = '\n'.join('  ' + p for p in candidates[:6])
        raise ValueError('旧版大目录里找到多个 business.db，无法判断用哪个。请把旧版目录整理成只保留一套 app：\n%s' % shown)
    return candidates[0]


def attachment_refs(source_db):
    try:
        con = sqlite3.connect(source_db)
        try:
            rows = con.execute("SELECT attachment_path FROM wbs_tasks WHERE COALESCE(attachment_path,'')<>''").fetchall()
        finally:
            con.close()
    except Exception:
        return []
    refs = []
    for row in rows:
        for item in str(row[0]).split(';'):
            item = item.strip()
            if item and not item.lower().startswith(('http://', 'https://')):
                refs.append(item)
    return refs


def candidate_upload_dirs(root, source_db):
    root = clean_path(root)
    base = os.path.dirname(os.path.abspath(source_db))
    direct = [
        os.path.join(base, 'plugins', 'wbs', 'uploads'),
        os.path.join(base, 'uploads'),
        os.path.join(base, 'wbs_uploads'),
        os.path.join(root, 'app', 'plugins', 'wbs', 'uploads'),
        os.path.join(root, 'app', 'uploads'),
        os.path.join(root, 'app', 'wbs_uploads'),
        os.path.join(root, 'plugins', 'wbs', 'uploads'),
        os.path.join(root, 'uploads'),
        os.path.join(root, 'wbs_uploads'),
    ]
    found = []
    for p in direct:
        if os.path.isdir(p):
            found.append(p)

    # 只扫旧包的 app 和根部，不扫 python 运行时；兼容附件放在插件自己的 uploads 子目录。
    scan_roots = [os.path.join(root, 'app'), os.path.join(root, 'data')]
    if os.path.basename(root).lower() == 'app':
        scan_roots = [root]
    skip_names = {'backups', 'backup', '.git', '__pycache__', 'node_modules', 'python'}
    skip_parts = ('before_convert', '.converting_', '回收站', 'recycle')
    for scan in scan_roots:
        if not os.path.isdir(scan):
            continue
        for dirpath, dirnames, _ in os.walk(scan):
            dirnames[:] = [d for d in dirnames if d.lower() not in skip_names and not any(x in d.lower() for x in skip_parts)]
            name = os.path.basename(dirpath).lower()
            if name in ('uploads', 'wbs_uploads') or dirpath.lower().replace('\\', '/').endswith('plugins/wbs/uploads'):
                found.append(dirpath)
    # 去重并保持顺序
    unique = []
    real = set()
    for p in found:
        key = os.path.normcase(os.path.realpath(p))
        if key in real:
            continue
        real.add(key)
        unique.append(p)
    return unique


def count_files(root):
    total = 0
    for _, _, files in os.walk(root):
        total += len(files)
    return total


def _ref_basename(raw):
    name = os.path.basename(unquote(str(raw or '')).replace('\\', '/'))
    return unicodedata.normalize('NFC', name).casefold()


def choose_attachment_roots(root, source_db, refs):
    candidates = candidate_upload_dirs(root, source_db)
    ref_names = {_ref_basename(x) for x in refs if x}
    # 旧附件不一定只放在 uploads 目录；再扫一遍 app/data，按文件名找命中目录。
    if ref_names:
        scan_roots = [os.path.join(root, 'app'), os.path.join(root, 'data')]
        if os.path.basename(root).lower() == 'app':
            scan_roots = [root]
        skip_names = {'backups', 'backup', '.git', '__pycache__', 'node_modules', 'python'}
        for scan in scan_roots:
            if not os.path.isdir(scan):
                continue
            for dirpath, dirnames, files in os.walk(scan):
                dirnames[:] = [d for d in dirnames if d.lower() not in skip_names]
                names = {unicodedata.normalize('NFC', f).casefold() for f in files}
                if ref_names & names:
                    candidates.append(dirpath)
    # 去重
    unique = []
    seen = set()
    for p in candidates:
        key = os.path.normcase(os.path.realpath(p))
        if key in seen:
            continue
        seen.add(key)
        unique.append(p)
    if not unique:
        return [], []
    assessed = []
    for p in unique:
        names = set()
        for _, _, files in os.walk(p):
            for f in files:
                names.add(unicodedata.normalize('NFC', f).casefold())
        hits = len(ref_names & names) if ref_names else 0
        assessed.append({'path': p, 'hits': hits, 'files': count_files(p)})
    assessed.sort(key=lambda x: (-x['hits'], x['path']))
    if refs:
        positive = [x for x in assessed if x['hits'] > 0]
        if positive:
            # 父目录已经覆盖子目录时，不再重复传入子目录。
            keep = []
            for x in sorted(positive, key=lambda y: (len(y['path']), y['path'])):
                if any(os.path.normcase(x['path']).startswith(os.path.normcase(k) + os.sep) for k in keep):
                    continue
                keep.append(x['path'])
            # 附件可能分散在多个目录，全部交给转换器做文件名索引。
            return keep, assessed
        return [assessed[0]['path']], assessed
    return [assessed[0]['path']], assessed


def app_version(app_dir):
    config = os.path.join(app_dir, 'config.py')
    if not os.path.isfile(config):
        return ''
    try:
        text = open(config, encoding='utf-8', errors='ignore').read()
        m = re.search(r"APP_VERSION\s*=\s*['\"]([^'\"]+)['\"]", text)
        return m.group(1) if m else ''
    except Exception:
        return ''


def prepare(data):
    source_root = clean_path(data.get('source_root') or data.get('source'))
    target_app = clean_path(data.get('target_app'))
    source_db = find_source_db(source_root)
    if not target_app:
        raise ValueError('请选择新版 app 目录')
    if not os.path.isdir(target_app):
        raise ValueError('新版 app 目录不存在：%s' % target_app)
    if not os.path.isfile(os.path.join(target_app, 'app.py')) or not os.path.isfile(os.path.join(target_app, 'config.py')):
        raise ValueError('新版 app 目录里缺少 app.py 或 config.py，请选对新版本 app 文件夹')
    if not os.path.isdir(os.path.join(target_app, 'plugins', 'wbs')):
        raise ValueError('新版 app 里没有 WBS 插件（plugins\\wbs），请先装好计划管理插件')
    version = app_version(target_app)
    if version:
        first = version.split('.')[0]
        if first.isdigit() and int(first) < 17:
            raise ValueError('选的是旧版 app（%s）。输出目标必须是新版本 app 目录，不能覆盖旧系统。' % version)
    target_db = os.path.join(target_app, 'business.db')
    if os.path.normcase(source_db) == os.path.normcase(target_db):
        raise ValueError('旧库和新版 app 的 business.db 是同一个文件，已停止，避免覆盖旧数据')
    target_attachments = os.path.join(target_app, 'plugins', 'wbs', 'uploads')
    refs = attachment_refs(source_db)
    attachment_roots, candidate_info = choose_attachment_roots(source_root, source_db, refs)
    validate_template()
    return {
        'source_root': source_root,
        'source_db': source_db,
        'target_app': target_app,
        'target_version': version,
        'target_db': target_db,
        'target_attachments': target_attachments,
        'attachment_roots': attachment_roots,
        'attachment_ref_count': len(refs),
        'attachment_candidates': candidate_info,
        'allow_missing': bool(data.get('allow_missing')),
    }


def converter_cmd(ctx, dry):
    cmd = [sys.executable, '-u', CONVERTER,
           '--source', ctx['source_db'],
           '--target', ctx['target_db'],
           '--template-db', TEMPLATE_DB,
           '--target-attachments', ctx['target_attachments']]
    for root in ctx['attachment_roots']:
        cmd += ['--attachments', root]
    if ctx['allow_missing']:
        cmd += ['--allow-missing-attachments']
    cmd += ['--dry-run'] if dry else ['--force']
    return cmd


def friendly_error(text):
    text = (text or '').strip()
    m = re.search(r'"error"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
    if m:
        try:
            msg = json.loads('"' + m.group(1) + '"')
        except Exception:
            msg = m.group(1)
        if msg:
            if '未找到附件目录' in msg:
                return '旧库有附件引用，但旧版大目录里没找到 uploads。请确认旧包完整；历史坏链可勾选“附件缺失时继续转换”。'
            if '目标已存在' in msg:
                return '新版 app 里已有 business.db，工具会先自动备份；如失败请关闭新系统后重试。'
            return msg
    if 'database is locked' in text or 'being used by another process' in text or 'WinError 32' in text:
        return '数据库被占用：请先关闭旧系统和新系统，结束残留的 python.exe 后重试。'
    if '源库缺少表' in text:
        return '旧版大目录里的 business.db 不是 V13 主库，缺少用户/WBS 表。'
    if '未找到附件目录' in text:
        return '旧库有附件引用，但没找到旧附件目录。请确认旧包完整；历史坏链可勾选“附件缺失时继续转换”。'
    if '"source_integrity_check": "failed"' in text or '完整性校验失败' in text:
        return '旧库完整性校验失败，请先备份并检查旧库文件。'
    if '模板' in text and ('缺少' in text or '不是空的' in text or '校验失败' in text):
        return '工具的空白库模板损坏，请重新解压完整的转换器压缩包。'
    if 'Permission denied' in text or '拒绝访问' in text or 'WinError 5' in text:
        return '没有写入权限：请关闭新系统，或把工具和新版 app 放到普通目录（不要放 C:\\Program Files）。'
    if '附件目标已存在' in text:
        return '输出附件目录已存在，工具会自动备份后覆盖；如仍失败请关闭新系统。'
    m = re.search(r'(?:RuntimeError|ValueError):\s*(.+)', text)
    if m:
        return m.group(1).strip()
    tail = '\n'.join(text.splitlines()[-8:])
    return tail or '转换失败，未返回具体错误。'


def count_attachment_refs(db_path):
    return len(attachment_refs(db_path))


def run_preview(ctx):
    cmd = converter_cmd(ctx, dry=True)
    log('预览: %s' % ' '.join(cmd))
    try:
        p = subprocess.run(cmd, cwd=ctx['target_app'], capture_output=True, text=True,
                           encoding='utf-8', errors='replace', timeout=300,
                           creationflags=(subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0))
    except subprocess.TimeoutExpired:
        raise ValueError('只读检查超时，请确认旧库没有损坏，且文件没有被其它程序占用。')
    if p.returncode != 0:
        raise ValueError(friendly_error(p.stderr or p.stdout))
    raw = (p.stdout or '').strip()
    try:
        report = json.loads(raw)
    except Exception:
        m = re.search(r'\{[\s\S]*\}\s*$', raw)
        if not m:
            raise ValueError('检查结果无法解析：%s' % raw[-500:])
        report = json.loads(m.group(0))
    return {
        'source_counts': report.get('source_counts') or {},
        'source_integrity_check': report.get('source_integrity_check'),
        'source_schema_version': report.get('source_schema_version'),
        'source_db': ctx['source_db'],
        'source_root': ctx['source_root'],
        'target_app': ctx['target_app'],
        'target_version': ctx['target_version'],
        'target_db': ctx['target_db'],
        'target_attachments': ctx['target_attachments'],
        'attachment_roots': ctx['attachment_roots'],
        'attachment_candidates': ctx['attachment_candidates'],
        'attachment_ref_count': ctx['attachment_ref_count'],
        'attachment_preview': report.get('attachment_preview') or {},
    }


def find_report(target_db, started_at):
    reports = glob(target_db + '.migration_report_*.json')
    reports = [x for x in reports if os.path.getmtime(x) >= started_at - 5]
    return max(reports, key=os.path.getmtime) if reports else ''


def run_conversion(job_id, ctx):
    started = time.time()
    job = JOBS[job_id]
    job['started'] = started
    cmd = converter_cmd(ctx, dry=False)
    log('转换: %s' % ' '.join(cmd))
    try:
        p = subprocess.run(cmd, cwd=ctx['target_app'], capture_output=True, text=True,
                           encoding='utf-8', errors='replace', timeout=3600,
                           creationflags=(subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0))
        job['elapsed'] = round(time.time() - started, 1)
        if p.returncode != 0:
            job['status'] = 'failed'
            job['error'] = friendly_error(p.stderr or p.stdout)
            log('转换失败: %s' % (p.stderr or p.stdout)[-1000:])
            return
        report_path = find_report(ctx['target_db'], started)
        report = {}
        if report_path:
            with open(report_path, encoding='utf-8') as f:
                report = json.load(f)
        job['status'] = 'success'
        job['result'] = {
            'counts': report.get('counts') or {},
            'warnings': report.get('warnings') or [],
            'backup': report.get('target_backup') or '',
            'attachments_backup': report.get('attachments_backup') or '',
            'report_path': report_path,
            'sha256': report.get('target_sha256') or '',
            'target_app': ctx['target_app'],
            'target_db': ctx['target_db'],
            'target_attachments': ctx['target_attachments'],
            'target_version': ctx['target_version'],
            'source_db': ctx['source_db'],
            'elapsed': job['elapsed'],
        }
        log('转换成功: %s' % report_path)
    except subprocess.TimeoutExpired:
        job['status'] = 'failed'
        job['error'] = '转换超时（超过 60 分钟），请检查旧库大小和附件数量。'
    except Exception as e:
        job['status'] = 'failed'
        job['error'] = friendly_error(str(e))
        log('转换异常: %s' % traceback.format_exc())


def open_browser_dialog(kind, purpose=''):
    if os.name != 'nt':
        raise ValueError('当前系统不支持自动弹窗选择，请手动填写本机路径。')
    if kind == 'file':
        script = '''
Add-Type -AssemblyName System.Windows.Forms
$d = New-Object System.Windows.Forms.OpenFileDialog
$d.Title = '选择旧版 business.db'
$d.Filter = 'SQLite 数据库 (*.db)|*.db|所有文件 (*.*)|*.*'
if ($d.ShowDialog() -eq 'OK') { [Console]::Out.Write($d.FileName) }
'''
    elif kind == 'save':
        script = '''
Add-Type -AssemblyName System.Windows.Forms
$d = New-Object System.Windows.Forms.SaveFileDialog
$d.Title = '选择输出 business.db 的保存位置'
$d.Filter = 'SQLite 数据库 (*.db)|*.db'
$d.FileName = 'business.db'
$d.AddExtension = $true
$d.DefaultExt = 'db'
$d.OverwritePrompt = $true
if ($d.ShowDialog() -eq 'OK') { [Console]::Out.Write($d.FileName) }
'''
    else:
        desc = '选择新版 app 目录' if purpose == 'target_app' else '选择旧版最外层大目录'
        script = '''
Add-Type -AssemblyName System.Windows.Forms
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = '%s'
$d.ShowNewFolderButton = $false
if ($d.ShowDialog() -eq 'OK') { [Console]::Out.Write($d.SelectedPath) }
''' % desc
    try:
        p = subprocess.run(['powershell', '-NoProfile', '-STA', '-Command', script],
                           capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=300,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    except FileNotFoundError:
        raise ValueError('系统找不到 PowerShell，请手动填写路径。')
    if p.returncode != 0:
        raise ValueError('打开选择窗口失败：%s' % (p.stderr or '')[-500:])
    path = (p.stdout or '').lstrip('\ufeff').strip()
    if not path:
        return {'cancelled': True, 'path': ''}
    return {'cancelled': False, 'path': path}


def open_folder(path):
    if not path or not os.path.isdir(path):
        raise ValueError('目录不存在，可能已被移动')
    if os.name == 'nt':
        os.startfile(path)  # noqa: S606
    else:
        subprocess.Popen(['xdg-open', path])


class Handler(BaseHTTPRequestHandler):
    server_version = 'V13ConverterGUI/1.3'

    def log_message(self, fmt, *args):
        pass

    def _send(self, obj, code=200, content_type='application/json; charset=utf-8'):
        data = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def _check_token(self):
        if self.headers.get('X-Token') != TOKEN:
            self._send({'ok': False, 'error': '会话已失效，请关闭页面后重新双击启动。'}, 403)
            return False
        return True

    def do_GET(self):
        global LAST_ACTIVE
        LAST_ACTIVE = time.time()
        parsed = urlparse(self.path)
        if parsed.path in ('/', '/index.html'):
            with open(UI_FILE, encoding='utf-8') as f:
                html = f.read().replace('{{TOKEN}}', TOKEN)
            self._send(html.encode('utf-8'), content_type='text/html; charset=utf-8')
            return
        if parsed.path == '/api/job':
            qs = parse_qs(parsed.query)
            jid = (qs.get('id') or [''])[0]
            with JOBS_LOCK:
                job = JOBS.get(jid)
            if not job:
                self._send({'ok': False, 'error': '任务不存在'}, 404)
                return
            out = {'ok': True, 'status': job['status'], 'elapsed': round(time.time() - job.get('started', time.time()), 1)}
            if job['status'] == 'success':
                out['result'] = job.get('result')
            if job['status'] == 'failed':
                out['error'] = job.get('error')
            self._send(out)
            return
        self._send({'ok': False, 'error': 'Not found'}, 404)

    def do_POST(self):
        global LAST_ACTIVE
        LAST_ACTIVE = time.time()
        if not self._check_token():
            return
        parsed = urlparse(self.path)
        try:
            data = json_body(self)
            if parsed.path == '/api/browse':
                self._send({'ok': True, **open_browser_dialog(data.get('kind') or 'dir', data.get('purpose') or '')})
            elif parsed.path == '/api/preview':
                ctx = prepare(data)
                self._send({'ok': True, 'preview': run_preview(ctx)})
            elif parsed.path == '/api/convert':
                ctx = prepare(data)
                job_id = secrets.token_hex(8)
                with JOBS_LOCK:
                    JOBS[job_id] = {'status': 'running', 'started': time.time(), 'ctx': ctx}
                t = threading.Thread(target=run_conversion, args=(job_id, ctx), daemon=True)
                t.start()
                self._send({'ok': True, 'job_id': job_id})
            elif parsed.path == '/api/open-folder':
                jid = data.get('job_id') or ''
                with JOBS_LOCK:
                    job = JOBS.get(jid)
                if not job or job.get('status') != 'success':
                    raise ValueError('没有可打开的转换结果')
                open_folder(job['result'].get('target_app'))
                self._send({'ok': True})
            elif parsed.path == '/api/shutdown':
                self._send({'ok': True})
                threading.Thread(target=lambda: (time.sleep(0.4), os._exit(0)), daemon=True).start()
            else:
                self._send({'ok': False, 'error': 'Not found'}, 404)
        except ValueError as e:
            self._send({'ok': False, 'error': str(e)})
        except Exception:
            log('接口异常: %s' % traceback.format_exc())
            self._send({'ok': False, 'error': '工具内部异常，详情见“运行日志.txt”。'})


def idle_guard():
    while True:
        time.sleep(60)
        with JOBS_LOCK:
            running = any(j.get('status') == 'running' for j in JOBS.values())
        if running:
            continue
        if time.time() - LAST_ACTIVE > 1800:
            log('空闲 30 分钟，自动退出')
            os._exit(0)


def main():
    html = open(UI_FILE, encoding='utf-8').read()
    if '{{TOKEN}}' not in html:
        raise RuntimeError('ui.html 缺少会话占位符')
    validate_template()
    host, base = '127.0.0.1', 8765
    last_err = None
    srv = None
    for port in range(base, base + 25):
        try:
            srv = ThreadingHTTPServer((host, port), Handler)
            break
        except OSError as e:
            last_err = e
            srv = None
    if srv is None:
        raise RuntimeError('本地端口 8765-8799 都被占用，请关闭其它程序后重试。%s' % last_err)
    url = 'http://%s:%s/?t=%s' % (host, port, TOKEN)
    log('启动: %s' % url)
    print('V13 转换器已启动：%s' % url, flush=True)
    threading.Thread(target=idle_guard, daemon=True).start()
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        log('启动失败: %s' % traceback.format_exc())
        if os.name == 'nt':
            try:
                import ctypes
                ctypes.windll.user32.MessageBoxW(0, str(exc), 'V13 转换器启动失败', 16)
            except Exception:
                pass
        raise
