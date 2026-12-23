# -*- coding: utf-8 -*-
"""只读适配器：把旧插件的上传文件映射成资料中心的统一索引。

原则：
1. 不写旧库、不改旧插件、不移动旧文件；
2. 文件本体路径优先用旧插件上传根 + 旧库里的 stored_name 还原；
3. 业务上下文只取负责人、参与人、计划/实际时间、关闭状态这类关键节点；
4. 找不到的上传人/时间标“缺失”，不猜、不硬编。
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from .db import abspath, app_root, ensure_schema, json_load, now, rel, safe_json, upsert_scan_state

# 上传根：以平台 app 根为基准
DEMAND_ROOT = 'plugins/demand_order/uploads'
WBS_ROOT = 'plugins/wbs/uploads'
DEPT_DB = 'data/dept_testing.db'
DEPT_ROOTS = ['data/dept_testing_uploads', 'dept_testing_uploads']

SKIP_DIRS = {'__pycache__', '.git', 'backups', 'backup', 'tmp', 'temp', 'cache', 'logs'}
_SCAN_LOCK = threading.Lock()
_SHA_CACHE = {}
_SHA_LOCK = threading.Lock()

SKIP_EXT = {'.db', '.sqlite', '.sqlite3', '.log', '.pyc', '.pem', '.key', '.crt', '.cer'}


# v17.9.48.0：只读连接池。
# 以前每次查询都新开一个 SQLite 连接（版本列表一页 316 次），Windows 上每次开库都要
# 走一遍文件打开 + 杀软扫描，单这一项就吃掉几秒。这里按“线程 + 库文件”复用连接：
# 调用方照旧 con.close()，实际是归还到池里，不真正关闭文件句柄。
_POOL = {}
_POOL_LOCK = threading.Lock()
_POOL_MAX = 6


class _PooledConnection(sqlite3.Connection):
    _pool_key = None
    _in_pool = False

    def close(self):
        if self._in_pool:
            return
        try:
            self.rollback()
        except Exception:
            pass
        key = self._pool_key
        try:
            with _POOL_LOCK:
                bucket = _POOL.setdefault(key, [])
                if len(bucket) < _POOL_MAX:
                    self._in_pool = True
                    bucket.append(self)
                    return
        except Exception:
            pass
        sqlite3.Connection.close(self)


def _ro(path):
    p = Path(rel_path(path)).resolve()
    if not p.exists():
        raise FileNotFoundError(p)
    key = (threading.get_ident(), str(p))
    with _POOL_LOCK:
        bucket = _POOL.get(key)
        if bucket:
            con = bucket.pop()
            con._in_pool = False
            return con
    con = sqlite3.connect(p.as_uri() + '?mode=ro', uri=True, timeout=10,
                          factory=_PooledConnection)
    con._pool_key = key
    con.row_factory = sqlite3.Row
    return con


def close_pool():
    """进程退出/线程回收时释放池里的句柄（测试与打包自检用）。"""
    with _POOL_LOCK:
        buckets = list(_POOL.values())
        _POOL.clear()
    for bucket in buckets:
        for con in bucket:
            try:
                sqlite3.Connection.close(con)
            except Exception:
                pass


def rel_path(path):
    if not path:
        return app_root()
    if os.path.isabs(path):
        return path
    return os.path.join(app_root(), path.replace('/', os.sep))


def _rows(cur):
    return [dict(r) for r in cur.fetchall()]


def _sha(path, limit_bytes=None):
    if not path or not os.path.isfile(path):
        return ''
    try:
        st = os.stat(path)
        cache_key = (os.path.abspath(path), st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        if limit_bytes is None:
            with _SHA_LOCK:
                cached = _SHA_CACHE.get(cache_key)
            if cached:
                return cached
    except OSError:
        cache_key = None
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    digest = h.hexdigest()
    if limit_bytes is None and cache_key:
        with _SHA_LOCK:
            if len(_SHA_CACHE) > 4000:
                _SHA_CACHE.clear()
            _SHA_CACHE[cache_key] = digest
    return digest


def _stat(path):
    if path and os.path.isfile(path):
        st = os.stat(path)
        return st.st_size, datetime.fromtimestamp(st.st_mtime).strftime('%Y-%m-%d %H:%M:%S')
    return 0, ''


def _name(path):
    return os.path.basename(path or '')


def _ext(path):
    return (os.path.splitext(path or '')[1] or '').lower()


def _item(**kw):
    base = dict(
        source_key='', sha256='', size=0, ext='', original_name='', stored_path='',
        source_plugin='', source_type='', source_id='', source_url='', page_url='',
        category='', title='', business_no='', product_code='', version_no='',
        owner='', participants='', uploader='', source_time='', status='active',
        context_json={}, note='',
    )
    base.update(kw)
    raw_path = base.get('stored_path') or ''
    if not raw_path:
        # 动态报告等只有下载路由、没有实体文件的索引，stored_path 必须保持为空；
        # 不能 abspath('') 得到站点根目录 '.'，否则会被当成实体文件去核验。
        base['stored_path'] = ''
        p = ''
    else:
        p = abspath(raw_path)
        # 数据库存相对 app 根的路径，跨机器/跨版本迁移才不会带死绝对路径
        base['stored_path'] = raw_path
    if p and os.path.isfile(p):
        size, mtime = _stat(p)
        base['size'] = base.get('size') or size
        base['sha256'] = base.get('sha256') or _sha(p)
        base['source_time'] = base.get('source_time') or mtime
        base['status'] = 'active'
    elif base.get('stored_path'):
        base['status'] = 'missing'
    base['ext'] = base.get('ext') or _ext(base.get('original_name') or base.get('stored_path'))
    return base


# --------------------------------------------------------------------------
# 需求工单附件
# --------------------------------------------------------------------------
def collect_demand():
    dbf = rel_path('data/demand_order.db')
    if not os.path.isfile(dbf):
        raise FileNotFoundError(dbf)
    con = _ro(dbf)
    try:
        tabs = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        if 'demand_order_attachments' not in tabs:
            return []
        rows = _rows(con.execute('SELECT * FROM demand_order_attachments ORDER BY id'))
        orders = {r['id']: r for r in _rows(con.execute('SELECT * FROM demand_order_orders ORDER BY id'))}
    finally:
        con.close()
    items = []
    for a in rows:
        o = orders.get(a.get('order_id')) or {}
        # 需求的 filename 存的是相对上传根的路径（demand_order/<id>/<uuid>.<ext>），
        # original_name 才是用户看到的原始文件名。不能把 filename 再拼一层目录。
        stored = a.get('filename') or a.get('stored_name') or ''
        if stored.replace('\\', '/').startswith('demand_order/'):
            path = os.path.join(DEMAND_ROOT, stored.replace('/', os.sep))
        else:
            path = os.path.join(DEMAND_ROOT, 'demand_order', str(a.get('order_id') or ''), stored)
        original = a.get('original_name') or os.path.basename(stored) or stored
        no = o.get('no') or ('REQ-%s' % a.get('order_id'))
        field = (a.get('field') or '').strip()
        field_label = {'dev_plan': '实现方案附件', 'self_test_points': '开发自测点附件',
                       'qa_test_points': '测试要点附件', 'test_plan': '测试方案附件'}.get(field, '需求附件')
        items.append(_item(
            source_key='demand_order:attachment:%s' % a.get('id'),
            source_plugin='demand_order', source_type=field_label, category=field_label,
            source_id=str(a.get('id')), source_url='/demand_orders/%s/scheme/file/%s' % (a.get('order_id'), a.get('id')),
            page_url='/demand_orders/%s' % a.get('order_id'),
            stored_path=path, original_name=original,
            title='%s · %s · %s' % (no, field_label, original),
            business_no=no, product_code=o.get('product_code') or '', version_no=o.get('version_no') or '',
            owner=o.get('owner') or o.get('scheme_owner') or '',
            uploader=a.get('uploaded_by') or '', source_time=a.get('uploaded_at') or '',
            context_json={
                '需求单号': no, '需求标题': o.get('title') or '', '需求状态': o.get('status') or '',
                '附件类型': field_label,
                '产品': o.get('product_code') or '', '版本': o.get('version_no') or '',
                '负责人': o.get('owner') or '', '方案负责人': o.get('scheme_owner') or '',
                '来源': o.get('source') or '', '优先级': o.get('priority') or '',
                '上传人': a.get('uploaded_by') or '缺失', '上传时间': a.get('uploaded_at') or '缺失',
            },
            note='需求工单附件；下载跳转原需求插件，继承原权限。',
        ))
    return items


# --------------------------------------------------------------------------
# WBS 产出物 + 关键节点
# --------------------------------------------------------------------------
def _wbs_status_logs(con):
    """从 operation_logs 的行内编辑记录还原任务状态变更。

    只认：任务#<id> + status: old → new。缺日志的任务在实际时间上标“缺失”，
    不用计划时间冒充实际时间。
    """
    logs = {}
    try:
        rows = _rows(con.execute(
            "SELECT id,created_at,action,detail,operator FROM operation_logs "
            "WHERE module='WBS' AND detail LIKE '%任务#%' AND detail LIKE '%status:%' "
            "ORDER BY created_at,id"))
    except Exception:
        return logs
    for r in rows:
        d = r.get('detail') or ''
        m = re.search(r'任务#(\d+)', d)
        s = re.search(r'status:\s*(.+?)\s*→\s*(.+?)(?:\s*$|\s*[;；])', d)
        if not m or not s:
            continue
        tid = int(m.group(1))
        logs.setdefault(tid, []).append({
            'at': r.get('created_at') or '',
            'old': s.group(1).strip(),
            'new': s.group(2).strip(),
            'operator': r.get('operator') or '',
        })
    return logs


def _wbs_closure(task, logs):
    """按当前状态和最后一次对应状态变更判定关闭结果。

    任务可能被重开：实际开始取最早进入“进行中”，实际结束只取最后一次进入
    当前关闭状态的时间，不能拿历史第一次完成时间冒充最终关闭时间。
    """
    plan_end = (task.get('plan_end') or '')[:10]
    actual_start = ''
    for x in logs:
        if (x.get('new') or '') == '进行中':
            actual_start = (x.get('at') or '')[:10]
            break

    status = task.get('status') or ''
    actual_end = ''
    close_kind = ''
    if status in ('已完成', '已取消'):
        matched = [x for x in logs if (x.get('new') or '') == status]
        if matched:
            actual_end = (matched[-1].get('at') or '')[:10]
        if status == '已取消':
            close_kind = '取消关闭'
        elif actual_end and plan_end and actual_end > plan_end:
            close_kind = '逾期关闭'
        else:
            close_kind = '正常关闭'
        if not actual_end:
            close_kind += '（实际时间缺失）'
    elif status != '已完成' and status != '已取消' and plan_end:
        if datetime.now().strftime('%Y-%m-%d') > plan_end:
            close_kind = '逾期未关闭'
    if not close_kind:
        if status == '进行中':
            close_kind = '进行中'
        elif status == '未开始':
            close_kind = '未开始'
        else:
            close_kind = '无法判定'
    return dict(actual_start=actual_start or '缺失', actual_end=actual_end or '缺失',
                closure=close_kind, log_count=len(logs))

def collect_wbs():
    dbf = rel_path('business.db')
    if not os.path.isfile(dbf):
        raise FileNotFoundError(dbf)
    con = _ro(dbf)
    try:
        projects = {r['id']: r for r in _rows(con.execute('SELECT * FROM wbs_projects ORDER BY id'))}
        tasks = _rows(con.execute('SELECT * FROM wbs_tasks ORDER BY id'))
        logs = _wbs_status_logs(con)
    finally:
        con.close()
    items = []
    for t in tasks:
        raw = (t.get('attachment_path') or '').strip()
        if not raw:
            continue
        names = [x.strip() for x in raw.split(';') if x.strip()]
        p = projects.get(t.get('project_id')) or {}
        hist = _wbs_closure(t, logs.get(t.get('id'), []))
        parts = '、'.join([x for x in [t.get('collaborators') or '', t.get('participants') or ''] if x])
        for fname in names:
            fname = fname.replace('\\', '/')
            # 新数据存 wbs/<文件名>，历史数据可能只存文件名。统一成相对 uploads 根的路径。
            download_name = fname if fname.startswith('wbs/') else ('wbs/' + fname)
            display_name = os.path.basename(fname)
            path = os.path.join(WBS_ROOT, download_name.replace('/', os.sep))
            items.append(_item(
                source_key='wbs:task:%s:%s' % (t.get('id'), fname),
                source_plugin='wbs', source_type='WBS产出物', category='WBS产出物',
                source_id=str(t.get('id')),
                source_url='/wbs/download/%s' % quote(download_name, safe=''),
                page_url='/wbs/projects/%s' % t.get('project_id'),
                stored_path=path, original_name=display_name,
                title='%s · %s' % (t.get('name') or ('WBS#%s' % t.get('id')), display_name),
                business_no=t.get('wbs_code') or ('WBS-%s' % t.get('id')),
                product_code=t.get('version_product') or p.get('product_code') or '',
                version_no=t.get('version_no') or p.get('version_no') or '',
                owner=t.get('owner') or '', participants=parts,
                uploader='', source_time='',
                context_json={
                    '项目': p.get('name') or '', '任务': t.get('name') or '',
                    'WBS编号': t.get('wbs_code') or '', '任务状态': t.get('status') or '',
                    '负责人': t.get('owner') or '缺失', '参与人': parts or '缺失',
                    '计划开始': t.get('plan_start') or '缺失', '计划结束': t.get('plan_end') or '缺失',
                    '实际开始': hist['actual_start'], '实际结束': hist['actual_end'],
                    '关闭结果': hist['closure'], '状态变更记录条数': hist['log_count'],
                    '文件名': display_name, '审批状态': t.get('approval_status') or '', '关联需求': t.get('demand_no') or '',
                    '版本': t.get('version_no') or '', '产品': t.get('version_product') or '',
                    '上传人': '缺失（WBS 未记录）', '上传时间': '缺失（WBS 未记录）',
                },
                note='WBS 任务产出物；实际时间来自 operation_logs 的状态变更，缺日志标缺失。',
            ))
    return items


# --------------------------------------------------------------------------
# 部门测试：测试产物、测试报告、执行附件
# --------------------------------------------------------------------------
def _dept_roots():
    return [x for x in DEPT_ROOTS if os.path.isdir(rel_path(x))]


def _dept_exec_file(stored, round_id, exec_id):
    """执行证明附件的实际目录是 <root>/<round>/<exec>/<file>，不是 attachments/。"""
    roots = _dept_roots() or DEPT_ROOTS
    for root in roots:
        p = os.path.join(root, str(round_id), str(exec_id), stored)
        if os.path.isfile(rel_path(p)):
            return p
    return os.path.join(roots[0], str(round_id), str(exec_id), stored)


def _dept_report_file(report):
    """解析部门测试报告实体路径。

    新数据是 local:<round>_<时间>.html；历史/演示数据可能只写了路由地址
    /dept_testing/rounds/<rid>/report.html。后者按轮次前缀回查报告目录，
    避免把实际存在的报告误标为缺失。
    """
    roots = _dept_roots() or DEPT_ROOTS
    u = (report.get('url') or '').strip()
    rid = report.get('round_id')
    if u.startswith(('http://', 'https://')):
        return ''
    names = []
    if u.startswith('local:'):
        names.append(u.split('local:', 1)[1])
    else:
        tail = u.split('?', 1)[0].rsplit('/', 1)[-1]
        if tail and tail.lower() not in ('report.html', 'file') and '.' in tail:
            names.append(tail)
    for root in roots:
        for name in names:
            p = os.path.join(root, 'reports', name)
            if os.path.isfile(rel_path(p)):
                return p
    if rid:
        for root in roots:
            d = rel_path(os.path.join(root, 'reports'))
            if not os.path.isdir(d):
                continue
            prefix = '%s_' % rid
            files = sorted(x for x in os.listdir(d)
                           if x.startswith(prefix) and x.lower().endswith(('.html', '.htm')))
            if files:
                return os.path.join(root, 'reports', files[-1])
    return os.path.join(roots[0], 'reports', names[0] if names else 'report.html')


def _dept_file(stored, campaign_id, round_id, sub='artifacts'):
    for root in _dept_roots():
        if sub == 'artifacts':
            cands = [os.path.join(root, 'artifacts', str(campaign_id), str(round_id), stored),
                     os.path.join(root, 'artifacts', str(campaign_id), stored)]
        else:
            cands = [os.path.join(root, sub, stored), os.path.join(root, sub, str(round_id), stored)]
        for c in cands:
            if os.path.isfile(rel_path(c)):
                return c
    # 返回首选候选，便于把缺失文件也列出来
    return os.path.join(_dept_roots()[0] if _dept_roots() else DEPT_ROOTS[0], sub,
                        str(campaign_id), str(round_id), stored)


def collect_dept():
    dbf = rel_path(DEPT_DB)
    if not os.path.isfile(dbf):
        raise FileNotFoundError(dbf)
    con = _ro(dbf)
    try:
        camps = {r['id']: r for r in _rows(con.execute('SELECT * FROM qt_campaigns ORDER BY id'))}
        rounds = {r['id']: r for r in _rows(con.execute('SELECT * FROM qt_rounds ORDER BY id'))}
        batches = {}
        try:
            batches = {r['round_id']: r for r in _rows(con.execute('SELECT * FROM dt_batches ORDER BY id'))}
        except Exception:
            pass
        arts = _rows(con.execute('SELECT * FROM qt_artifacts ORDER BY id'))
        reports = _rows(con.execute('SELECT * FROM qt_reports ORDER BY id'))
        atts = []
        try:
            # qt_exec_attachments 只有 exec_id，必须 join 出 round/campaign，
            # 否则执行证明的目录和版本归属都会丢。
            atts = _rows(con.execute(
                'SELECT a.*, e.round_id AS round_id, rd.campaign_id AS campaign_id '
                'FROM qt_exec_attachments a '
                'JOIN qt_executions e ON e.id=a.exec_id '
                'JOIN qt_rounds rd ON rd.id=e.round_id ORDER BY a.id'))
        except Exception:
            pass
    finally:
        con.close()
    items = []
    for a in arts:
        c = camps.get(a.get('campaign_id')) or {}
        r = rounds.get(a.get('round_id')) or {}
        b = batches.get(a.get('round_id')) or {}
        stored = a.get('stored_name') or ''
        path = _dept_file(stored, a.get('campaign_id'), a.get('round_id'))
        items.append(_item(
            source_key='dept_testing:artifact:%s' % a.get('id'),
            source_plugin='dept_testing', source_type='测试产物', category=a.get('category') or '测试产物',
            source_id=str(a.get('id')), source_url='/dept_testing/artifacts/%s/download' % a.get('id'),
            page_url='/dept_testing/rounds/%s' % a.get('round_id') if a.get('round_id') else '/dept_testing/campaigns/%s' % a.get('campaign_id'),
            stored_path=path, original_name=a.get('file_name') or stored,
            title='%s · %s' % (a.get('file_name') or stored, b.get('batch_no') or ('测试批次%s' % a.get('campaign_id'))),
            business_no=b.get('batch_no') or '', product_code=b.get('product_code') or c.get('product_code') or '',
            version_no=b.get('version_no') or c.get('version_no') or '',
            owner=c.get('owner') or '', participants='',
            uploader=a.get('uploaded_by') or '', source_time=a.get('uploaded_at') or '',
            context_json={
                '测试批次': b.get('batch_no') or '', '测试任务': c.get('name') or '',
                '测试轮次': r.get('name') or r.get('round_no') or '', '版本': b.get('version_no') or c.get('version_no') or '',
                '产品': b.get('product_code') or c.get('product_code') or '',
                '产物类别': a.get('category') or '', '是否主包': '是' if a.get('is_primary') else '否',
                '上传人': a.get('uploaded_by') or '缺失', '上传时间': a.get('uploaded_at') or '缺失',
                'SHA256': a.get('sha256') or '',
            },
            note='部门测试产物；下载跳转原部门测试插件。',
        ))
    for r in reports:
        c = camps.get(r.get('campaign_id')) or {}
        rd = rounds.get(r.get('round_id')) or {}
        b = batches.get(r.get('round_id')) or {}
        url = r.get('url') or ''
        stored = url.split('local:', 1)[1] if url.startswith('local:') else url.rsplit('/', 1)[-1]
        path = _dept_report_file(r)
        # 历史/演示数据只有报告路由（/dept_testing/rounds/<rid>/report.html），
        # 没有实体文件。这类报告按“动态报告”建链接索引，不参与物理文件完整性核验。
        link_only = bool(path) and not os.path.isfile(rel_path(path)) and not url.startswith('local:')
        if link_only:
            path = ''
        orig = _name(stored)
        if not orig or orig.lower() in ('report.html', 'file'):
            orig = os.path.basename(path)
        items.append(_item(
            source_key='dept_testing:report:%s' % r.get('id'),
            source_plugin='dept_testing', source_type='测试报告', category='测试报告',
            source_id=str(r.get('id')), source_url='/dept_testing/reports/%s/file' % r.get('id'),
            page_url='/dept_testing/rounds/%s' % r.get('round_id') if r.get('round_id') else '/dept_testing/campaigns/%s' % r.get('campaign_id'),
            stored_path=path, status='active', original_name=orig or (r.get('title') or '测试报告') + '.html',
            title=r.get('title') or '测试报告', business_no=b.get('batch_no') or '',
            product_code=b.get('product_code') or c.get('product_code') or '',
            version_no=b.get('version_no') or c.get('version_no') or '',
            owner=c.get('owner') or '', participants='', uploader=r.get('uploaded_by') or '',
            source_time=r.get('created_at') or '', context_json={
                '测试批次': b.get('batch_no') or '', '测试任务': c.get('name') or '',
                '测试轮次': rd.get('name') or rd.get('round_no') or '',
                '版本': b.get('version_no') or c.get('version_no') or '',
                '产品': b.get('product_code') or c.get('product_code') or '',
                '报告标题': r.get('title') or '', '上传人': r.get('uploaded_by') or '缺失',
                '上传时间': r.get('created_at') or '缺失',
            },
            note='部门测试原始报告；版本测试报告由资料中心另行汇总。',
        ))
    for a in atts:
        rd = rounds.get(a.get('round_id')) or {}
        b = batches.get(a.get('round_id')) or {}
        c = camps.get(a.get('campaign_id')) or {}
        path = _dept_exec_file(a.get('stored_name') or '', a.get('round_id'), a.get('exec_id'))
        items.append(_item(
            source_key='dept_testing:attachment:%s' % a.get('id'),
            source_plugin='dept_testing', source_type='执行附件', category='执行附件',
            source_id=str(a.get('id')), source_url='/dept_testing/attachments/%s' % a.get('id'),
            page_url='/dept_testing/rounds/%s' % a.get('round_id'),
            stored_path=path, original_name=a.get('file_name') or a.get('stored_name') or '',
            title='%s · %s' % (b.get('batch_no') or rd.get('name') or '执行附件', a.get('file_name') or ''),
            business_no=b.get('batch_no') or '', product_code=b.get('product_code') or c.get('product_code') or '',
            version_no=b.get('version_no') or c.get('version_no') or '',
            owner=c.get('owner') or '', uploader=a.get('uploaded_by') or '',
            source_time=a.get('created_at') or '',
            context_json={'测试批次': b.get('batch_no') or '', '测试任务': c.get('name') or '',
                          '测试轮次': rd.get('name') or '', '上传人': a.get('uploaded_by') or '缺失',
                          '上传时间': a.get('created_at') or '缺失'},
            note='部门测试执行附件。',
        ))
    return items


# --------------------------------------------------------------------------
# 目录兜底：只读扫描旧上传根，纳入未被业务表引用的文件
# --------------------------------------------------------------------------
def _walk_files(root, limit=6000):
    root_abs = rel_path(root)
    if not os.path.isdir(root_abs):
        return []
    out = []
    for dirpath, dirnames, filenames in os.walk(root_abs):
        dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIRS]
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            if _ext(fn) in SKIP_EXT:
                continue
            out.append(p)
            if len(out) >= limit:
                return out
    return out


def _legacy_upload_roots():
    """动态收集历史上传根，避免在主代码里写死已退役的插件 id。"""
    roots = []
    for base in ('data', '.'):
        p = rel_path(base)
        if not os.path.isdir(p):
            continue
        for name in os.listdir(p):
            if not name.endswith('_uploads') or name == 'dept_testing_uploads':
                continue
            roots.append(os.path.join(base, name))
    return roots


def collect_orphans(known_paths):
    roots = ([DEMAND_ROOT, WBS_ROOT] + _dept_roots() + _legacy_upload_roots() +
             ['uploads', 'plugins/version_plan/uploads', 'plugins/release_archive/uploads'])
    items = []
    for root in roots:
        for p in _walk_files(root):
            r = rel(p)
            if r in known_paths:
                continue
            items.append(_item(
                source_key='orphan:%s' % hashlib.sha1(r.encode('utf-8')).hexdigest(),
                source_plugin='file_system', source_type='目录内文件', category='未归属文件',
                source_id='', stored_path=r, original_name=os.path.basename(p),
                title=os.path.basename(p), status='active', uploader='',
                source_time=(_stat(p)[1]),
                context_json={'索引方式': '上传目录兜底',
                              '说明': '未在旧插件业务表中找到引用，可能是历史文件或中间产物。'},
                note='目录兜底索引；仅供查找，不代表有业务归属。',
            ))
    return items


def collect_all():
    ensure_schema()
    items, errors = [], []
    for name, fn in [('demand_order', collect_demand), ('wbs', collect_wbs), ('dept_testing', collect_dept)]:
        try:
            got = fn()
            items.extend(got)
            upsert_scan_state(name, 'ok', '%s 个文件' % len(got))
        except Exception as e:
            errors.append('%s: %s' % (name, e))
            upsert_scan_state(name, 'error', str(e))
    known = {rel(x.get('stored_path') or '') for x in items if x.get('stored_path')}
    try:
        items.extend(collect_orphans(known))
        upsert_scan_state('orphan_scan', 'ok', '完成')
    except Exception as e:
        errors.append('orphan_scan: %s' % e)
        upsert_scan_state('orphan_scan', 'error', str(e))
    return items, errors


# --------------------------------------------------------------------------
# 写入本插件索引
# --------------------------------------------------------------------------
def _add_event(con, file_id, event_type, detail=None, actor=''):
    con.execute('INSERT INTO fc_events(file_id,bundle_id,event_type,actor,at,detail_json) VALUES (?,?,?,?,?,?)',
                (int(file_id or 0), 0, event_type, actor or '', now(), safe_json(detail or {})))


def _upsert(con, item):
    key = item['source_key']
    row = con.execute('SELECT * FROM fc_files WHERE source_key=?', (key,)).fetchone()
    payload = dict(
        sha256=item.get('sha256') or '', size=int(item.get('size') or 0), ext=item.get('ext') or '',
        original_name=item.get('original_name') or '', stored_path=rel(item.get('stored_path') or ''),
        source_plugin=item.get('source_plugin') or '', source_type=item.get('source_type') or '',
        source_id=item.get('source_id') or '', source_url=item.get('source_url') or '',
        page_url=item.get('page_url') or '', category=item.get('category') or '',
        title=item.get('title') or '', business_no=item.get('business_no') or '',
        product_code=item.get('product_code') or '', version_no=item.get('version_no') or '',
        owner=item.get('owner') or '', participants=item.get('participants') or '',
        uploader=item.get('uploader') or '', source_time=item.get('source_time') or '',
        status=item.get('status') or 'active', context_json=safe_json(item.get('context_json') or {}),
        note=item.get('note') or '', last_seen=now(), updated_at=now(),
    )
    if row:
        old = dict(row)
        con.execute('''UPDATE fc_files SET sha256=?,size=?,ext=?,original_name=?,stored_path=?,
            source_plugin=?,source_type=?,source_id=?,source_url=?,page_url=?,category=?,title=?,
            business_no=?,product_code=?,version_no=?,owner=?,participants=?,uploader=?,source_time=?,
            status=?,context_json=?,note=?,last_seen=?,updated_at=? WHERE id=?''',
                    (payload['sha256'], payload['size'], payload['ext'], payload['original_name'],
                     payload['stored_path'], payload['source_plugin'], payload['source_type'],
                     payload['source_id'], payload['source_url'], payload['page_url'], payload['category'],
                     payload['title'], payload['business_no'], payload['product_code'], payload['version_no'],
                     payload['owner'], payload['participants'], payload['uploader'], payload['source_time'],
                     payload['status'], payload['context_json'], payload['note'], payload['last_seen'],
                     payload['updated_at'], old['id']))
        fid = old['id']
        if old.get('status') != payload['status']:
            _add_event(con, fid, 'recovered' if payload['status'] == 'active' else 'missing',
                       {'from': old.get('status'), 'to': payload['status']})
        if old.get('sha256') and payload.get('sha256') and old['sha256'] != payload['sha256']:
            _add_event(con, fid, 'content_changed', {'old': old['sha256'], 'new': payload['sha256']})
    else:
        cur = con.execute('''INSERT INTO fc_files(source_key,sha256,size,ext,original_name,stored_path,
            source_plugin,source_type,source_id,source_url,page_url,category,title,business_no,product_code,
            version_no,owner,participants,uploader,source_time,first_seen,last_seen,status,context_json,
            note,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                          (key, payload['sha256'], payload['size'], payload['ext'], payload['original_name'],
                           payload['stored_path'], payload['source_plugin'], payload['source_type'],
                           payload['source_id'], payload['source_url'], payload['page_url'], payload['category'],
                           payload['title'], payload['business_no'], payload['product_code'],
                           payload['version_no'], payload['owner'], payload['participants'], payload['uploader'],
                           payload['source_time'], now(), now(), payload['status'], payload['context_json'],
                           payload['note'], now(), now()))
        fid = cur.lastrowid
        _add_event(con, fid, 'indexed', {'source': payload['source_plugin']})
    con.execute('DELETE FROM fc_links WHERE file_id=?', (fid,))
    con.execute('''INSERT INTO fc_links(file_id,plugin,entity_type,entity_id,business_no,product_code,
        version_no,relation,page_url,confidence,detail_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                (fid, payload['source_plugin'], payload['source_type'], payload['source_id'],
                 payload['business_no'], payload['product_code'], payload['version_no'],
                 '来源', payload['page_url'], 'original', payload['context_json'], now()))
    return fid


def scan_all():
    """全量/增量扫描。返回 (新增或更新数, 缺失数, 错误列表)。"""
    with _SCAN_LOCK:
        return _scan_all()


def _scan_all():
    ensure_schema()
    items, errors = collect_all()
    keys = {x['source_key'] for x in items}
    con = sqlite3.connect(rel_path('data/file_center.db'))
    con.row_factory = sqlite3.Row
    changed = missing = 0
    try:
        for item in items:
            _upsert(con, item)
            changed += 1
        rows = con.execute("SELECT id,source_key,status FROM fc_files WHERE source_plugin IN ('demand_order','wbs','dept_testing','file_system')").fetchall()
        for r in rows:
            if r['source_key'] not in keys and r['status'] == 'active':
                con.execute("UPDATE fc_files SET status='missing',last_seen=?,updated_at=? WHERE id=?",
                            (now(), now(), r['id']))
                _add_event(con, r['id'], 'missing', {'reason': '扫描未再发现'})
                missing += 1
        con.commit()
    finally:
        con.close()
    upsert_scan_state('scan', 'ok', '索引 %s 项，缺失 %s 项；错误 %s' % (len(items), missing, len(errors)))
    return len(items), missing, errors


def health():
    """轻量健康检查：数据源是否可读、索引数量、路径缺失。"""
    out = {'db': rel_path('data/file_center.db'), 'sources': [], 'counts': {}}
    for name, dbf, tables in [
        ('demand_order', 'data/demand_order.db', ['demand_order_orders', 'demand_order_attachments']),
        ('wbs', 'business.db', ['wbs_projects', 'wbs_tasks', 'operation_logs']),
        ('dept_testing', 'data/dept_testing.db', ['qt_campaigns', 'qt_rounds', 'qt_artifacts', 'qt_reports']),
        ('version_plan', 'data/version_plan.db', ['version_plan_versions', 'version_plan_releases']),
    ]:
        row = {'name': name, 'db': dbf, 'ok': False, 'tables': [], 'error': ''}
        try:
            con = _ro(dbf)
            tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            row['tables'] = [t for t in tables if t in tabs]
            row['ok'] = len(row['tables']) == len(tables)
            if not row['ok']:
                row['error'] = '缺表：%s' % (', '.join(set(tables) - tabs) or '-')
            con.close()
        except Exception as e:
            row['error'] = str(e)
        out['sources'].append(row)
    try:
        con = sqlite3.connect(rel_path('data/file_center.db'))
        con.row_factory = sqlite3.Row
        out['counts'] = {
            'files': con.execute('SELECT COUNT(*) FROM fc_files').fetchone()[0],
            'active': con.execute("SELECT COUNT(*) FROM fc_files WHERE status='active'").fetchone()[0],
            'missing': con.execute("SELECT COUNT(*) FROM fc_files WHERE status='missing'").fetchone()[0],
            'orphan': con.execute("SELECT COUNT(*) FROM fc_files WHERE category='未归属文件'").fetchone()[0],
            'bundles': con.execute('SELECT COUNT(*) FROM fc_bundles').fetchone()[0],
        }
        out['scan_states'] = _rows(con.execute('SELECT * FROM fc_scan_state ORDER BY source'))
        con.close()
    except Exception as e:
        out['error'] = str(e)
    return out
