# -*- coding: utf-8 -*-
"""质量测试系统插件（1.2.0 原生版）。

设计原则（与平台「统一契约」一致）：
  - 安装即功能：页面由平台自己渲染，不嵌外部系统、不依赖外部地址、不需要任何配置；
  - 数据在自己库里：用例/缺陷/执行记录存在插件独立库（upload 插件），平台 AI 直接可读；
  - 表走统一入口：全部 create_plugin_table() 建表，插件管理页可见，备份一并覆盖；
  - 外部系统只作为「数据来源」：通过导入 JSON / CSV 进数据，不参与页面渲染。

对应平台规范：插件必须自带可用功能，不得以「外链壳」为形态（见《插件开发规范》§10）。
"""
import csv
import io
import json
import time

from flask import (flash, redirect, render_template, request, session, url_for)
from plugin_system import create_plugin_table, get_db, log_operation
from plugins.base import make_blueprint

from . import settings

blueprint = make_blueprint('quality_testing', __name__,
                           template_folder='templates',
                           static_folder=None,
                           url_prefix='/quality_testing')

CASE_STATUS = ('未执行', '通过', '失败', '阻塞')
BUG_STATUS = ('待处理', '处理中', '已修复', '已关闭')
SEVERITIES = ('致命', '严重', '一般', '轻微')

# 逻辑表名（manifest 声明这三个，物理名由平台分配，通过 get_table_name 取）
T_CASES = 'qt_case_items'
T_BUGS = 'qt_bug_items'
T_RUNS = 'qt_run_items'

_DDL = {
    T_CASES: '''CREATE TABLE IF NOT EXISTS qt_case_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        case_no TEXT, title TEXT, module TEXT, priority TEXT,
        exec_status TEXT, owner TEXT, remark TEXT,
        created_at TEXT, updated_at TEXT);
        CREATE INDEX IF NOT EXISTS qt_case_items_created ON qt_case_items(created_at DESC);
        CREATE INDEX IF NOT EXISTS qt_case_items_status ON qt_case_items(exec_status)''',
    T_BUGS: '''CREATE TABLE IF NOT EXISTS qt_bug_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bug_no TEXT, title TEXT, severity TEXT, bug_status TEXT,
        owner TEXT, case_no TEXT, remark TEXT,
        created_at TEXT, updated_at TEXT);
        CREATE INDEX IF NOT EXISTS qt_bug_items_created ON qt_bug_items(created_at DESC);
        CREATE INDEX IF NOT EXISTS qt_bug_items_status ON qt_bug_items(bug_status)''',
    T_RUNS: '''CREATE TABLE IF NOT EXISTS qt_run_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_no TEXT, name TEXT, total INTEGER, passed INTEGER, failed INTEGER,
        run_at TEXT, remark TEXT, created_at TEXT, updated_at TEXT);
        CREATE INDEX IF NOT EXISTS qt_run_items_created ON qt_run_items(created_at DESC)''',
}

# 表单字段（顺序即页面展示顺序）
FIELDS = {
    'cases': [('case_no', '用例编号', 'text'), ('title', '标题', 'text'),
              ('module', '模块', 'text'), ('priority', '优先级', 'text'),
              ('exec_status', '执行状态', 'select'), ('owner', '负责人', 'text'),
              ('remark', '备注', 'text')],
    'bugs': [('bug_no', '缺陷编号', 'text'), ('title', '标题', 'text'),
             ('severity', '严重级别', 'select'), ('bug_status', '状态', 'select'),
             ('owner', '负责人', 'text'), ('case_no', '关联用例', 'text'),
             ('remark', '备注', 'text')],
    'runs': [('run_no', '批次号', 'text'), ('name', '批次名称', 'text'),
             ('total', '总数', 'number'), ('passed', '通过', 'number'),
             ('failed', '失败', 'number'), ('run_at', '执行时间', 'text'),
             ('remark', '备注', 'text')],
}

# 导入时的列名别名（中文/英文/常见变体 → 标准字段）
ALIAS = {
    'case_no': ('用例编号', '编号', '用例id', 'case_id', 'caseid', '用例号'),
    'title': ('标题', '用例标题', '缺陷标题', '名称', 'title', 'name'),
    'module': ('模块', '所属模块', '功能模块', 'module'),
    'priority': ('优先级', '级别', 'priority', 'p'),
    'exec_status': ('执行状态', '状态', '结果', 'status', 'result'),
    'owner': ('负责人', '执行人', '处理人', 'owner', 'assignee'),
    'remark': ('备注', '说明', 'remark', 'note', 'comment'),
    'bug_no': ('缺陷编号', 'bug编号', 'bug_id', '缺陷id'),
    'severity': ('严重程度', '严重级别', '级别', 'severity', '级别/严重度'),
    'bug_status': ('缺陷状态', '处理状态', '状态', 'status'),
    'case_no_rel': ('关联用例', '关联用例编号', 'related_case'),
    'run_no': ('批次号', '批次', 'run_id', '执行批次'),
    'name': ('名称', '批次名称', '标题', 'name', 'title'),
    'total': ('总数', '用例总数', 'total', 'count'),
    'passed': ('通过', '通过数', 'passed', 'pass'),
    'failed': ('失败', '失败数', 'failed', 'fail'),
    'run_at': ('执行时间', '时间', '日期', 'run_at', 'date'),
}


# ---------------------------------------------------------------- 基础工具
def _now():
    return time.strftime('%Y-%m-%d %H:%M:%S')


def _is_admin():
    """平台 session 只存 username，角色必须查主库（插件请求内 get_db() 会路由到插件库）。"""
    username = session.get('username')
    if not username:
        return False
    try:
        from plugin_system import _main_db
        row = _main_db().execute(
            'SELECT role, COALESCE(deleted, 0) AS deleted FROM users WHERE username=?',
            (username,)).fetchone()
        return bool(row) and row['role'] == 'platform_admin' and not row['deleted']
    except Exception:
        return False


def _ensure_tables():
    for logical, ddl in _DDL.items():
        create_plugin_table('quality_testing', logical, ddl)


def _safe_log(action, detail):
    try:
        log_operation('质量测试', action, detail, session.get('username'))
    except Exception:
        pass


def _pick(d, *names):
    """按别名取值（大小写/空格不敏感），取不到返回 ''。"""
    if not isinstance(d, dict):
        return ''
    low = {str(k).strip().lower(): v for k, v in d.items()}
    for n in names:
        v = low.get(str(n).strip().lower())
        if v not in (None, ''):
            return str(v).strip()
    return ''


def _int(v, default=0):
    try:
        return int(float(str(v).strip() or default))
    except Exception:
        return default


def _row_payload(kind, form):
    """把表单/JSON 行规整成 {字段: 值}。"""
    allowed = [f[0] for f in FIELDS[kind]]
    out = {}
    for k in allowed:
        v = form.get(k, '')
        if isinstance(v, str):
            v = v.strip()
        out[k] = _int(v) if k in ('total', 'passed', 'failed') else v
    return out


# ---------------------------------------------------------------- 页面
@blueprint.route('/', methods=['GET'])
def index():
    _ensure_tables()
    db = get_db()

    def rows(table, order):
        try:
            return [dict(r) for r in db.execute(f'SELECT * FROM {table} ORDER BY {order}').fetchall()]
        except Exception:
            return []

    cases = rows(T_CASES, 'id DESC')
    bugs = rows(T_BUGS, 'id DESC')
    runs = rows(T_RUNS, 'id DESC')

    total = len(cases)
    passed = sum(1 for c in cases if (c.get('exec_status') or '') == '通过')
    failed = sum(1 for c in cases if (c.get('exec_status') or '') == '失败')
    rate = f'{passed * 100 // total}%' if total else '—'
    open_bugs = sum(1 for b in bugs if (b.get('bug_status') or '') in ('待处理', '处理中'))

    stats = {
        'cases': total, 'passed': passed, 'failed': failed,
        'rate': rate, 'bugs': len(bugs), 'open_bugs': open_bugs, 'runs': len(runs),
        'last_run': runs[0].get('run_at') if runs else '',
    }
    eid_case = request.args.get('edit_case', type=int)
    eid_bug = request.args.get('edit_bug', type=int)
    eid_run = request.args.get('edit_run', type=int)
    edit_rows = {
        'cases': next((c for c in cases if c.get('id') == eid_case), None) if eid_case else None,
        'bugs': next((b for b in bugs if b.get('id') == eid_bug), None) if eid_bug else None,
        'runs': next((x for x in runs if x.get('id') == eid_run), None) if eid_run else None,
    }
    return render_template('quality_testing_index.html', cases=cases, bugs=bugs, runs=runs,
                           stats=stats, fields=FIELDS, case_status=CASE_STATUS,
                           bug_status=BUG_STATUS, severities=SEVERITIES,
                           active_tab=request.args.get('tab') or 'cases',
                           edit_rows=edit_rows, is_admin=_is_admin())


@blueprint.route('/save/<kind>', methods=['POST'])
def save(kind):
    _ensure_tables()
    if kind not in FIELDS:
        flash('未知的数据类型', 'error')
        return redirect(url_for('quality_testing.index'))
    db = get_db()
    table = {k: v for k, v in (('cases', T_CASES), ('bugs', T_BUGS), ('runs', T_RUNS))}[kind]
    rid = request.form.get('id', '').strip()
    data = _row_payload(kind, request.form)
    now = _now()

    # 必填校验：编号 + 标题
    no_key, title_key = ('case_no', 'title') if kind == 'cases' else \
                        ('bug_no', 'title') if kind == 'bugs' else ('run_no', 'name')
    if not data.get(no_key) or not data.get(title_key):
        flash(f'请至少填写「{dict((f[0], f[1]) for f in FIELDS[kind])[no_key]}」和标题', 'warning')
        return redirect(url_for('quality_testing.index', tab=kind))

    cols = list(data.keys())
    if rid:
        sql = f'UPDATE {table} SET ' + ', '.join(f'{c}=?' for c in cols) + ', updated_at=? WHERE id=?'
        db.execute(sql, [data[c] for c in cols] + [now, int(rid)])
        action = '编辑'
    else:
        sql = f'INSERT INTO {table} (' + ','.join(cols) + ', created_at, updated_at) VALUES (' + \
              ','.join('?' * len(cols)) + ',?,?)'
        db.execute(sql, [data[c] for c in cols] + [now, now])
        action = '新增'
    db.commit()

    label = data.get(no_key)
    names = {'cases': '用例', 'bugs': '缺陷', 'runs': '执行批次'}
    _safe_log(f'{action}{names[kind]}', f'{label} {data.get(title_key)}')
    flash(f'{action}成功：{label} {data.get(title_key)}', 'success')
    return redirect(url_for('quality_testing.index', tab=kind))


@blueprint.route('/delete/<kind>/<int:rid>', methods=['POST'])
def delete(kind, rid):
    _ensure_tables()
    if not _is_admin():
        flash('只有平台管理员可以删除记录', 'error')
        return redirect(url_for('quality_testing.index', tab=kind))
    if kind not in FIELDS:
        flash('未知的数据类型', 'error')
        return redirect(url_for('quality_testing.index'))
    db = get_db()
    table = {'cases': T_CASES, 'bugs': T_BUGS, 'runs': T_RUNS}[kind]
    row = db.execute(f'SELECT * FROM {table} WHERE id=?', (rid,)).fetchone()
    if not row:
        flash('记录不存在或已被删除', 'warning')
        return redirect(url_for('quality_testing.index', tab=kind))
    db.execute(f'DELETE FROM {table} WHERE id=?', (rid,))
    db.commit()
    _safe_log('删除记录', f'{table}#{rid} {dict(row).get("title") or dict(row).get("name") or ""}')
    flash('已删除 1 条记录', 'success')
    return redirect(url_for('quality_testing.index', tab=kind))


# ---------------------------------------------------------------- 导入
def _iter_import_rows(payload):
    """返回 [(kind, rows)]：兼容 3 种结构。
    1) {"cases":[...],"bugs":[...],"runs":[...]}
    2) {"tables":[{"name":"...","rows":[...]}]}   —— 外部系统导出格式
    3) 纯数组 [ {...}, ... ]                       —— 按列名猜类型
    """
    out = []
    if isinstance(payload, dict):
        for kind in ('cases', 'bugs', 'runs'):
            v = payload.get(kind)
            if isinstance(v, list):
                out.append((kind, v))
        tables = payload.get('tables')
        if isinstance(tables, list):
            for t in tables:
                if not isinstance(t, dict):
                    continue
                name = str(t.get('name') or t.get('logical_name') or '').lower()
                rws = t.get('rows') if isinstance(t.get('rows'), list) else t.get('data')
                if not isinstance(rws, list) or not rws:
                    continue
                kind = 'bugs' if ('bug' in name or '缺陷' in name) else \
                       'runs' if ('run' in name or '执行' in name or '批次' in name) else 'cases'
                out.append((kind, rws))
    elif isinstance(payload, list):
        kind = 'cases'
        if payload and isinstance(payload[0], dict):
            keys = ' '.join(str(k) for k in payload[0].keys())
            if '缺陷' in keys or 'bug' in keys.lower():
                kind = 'bugs'
            elif '批次' in keys or 'run' in keys.lower():
                kind = 'runs'
        out.append((kind, payload))
    return out


@blueprint.route('/import', methods=['POST'])
def import_data():
    _ensure_tables()
    f = request.files.get('file')
    if not f or not f.filename:
        flash('请先选择要导入的文件', 'warning')
        return redirect(url_for('quality_testing.index'))
    filename = f.filename.lower()
    if not filename.endswith(('.json', '.csv')):
        flash('只支持 .json / .csv 文件', 'error')
        return redirect(url_for('quality_testing.index'))

    raw = f.read()
    if len(raw) > settings.MAX_IMPORT_BYTES:
        flash(f'文件超过 {settings.MAX_IMPORT_BYTES // 1024 // 1024}MB 上限，已拒绝导入', 'error')
        return redirect(url_for('quality_testing.index'))

    # 解析
    text = None
    for enc in ('utf-8-sig', 'utf-8', 'gbk'):
        try:
            text = raw.decode(enc)
            break
        except Exception:
            continue
    if text is None:
        flash('文件编码无法识别（请用 UTF-8 或 GBK 保存后重试）', 'error')
        return redirect(url_for('quality_testing.index'))

    if filename.endswith('.json'):
        try:
            payload = json.loads(text)
        except Exception as e:
            flash(f'JSON 格式错误，无法解析：{e}', 'error')
            return redirect(url_for('quality_testing.index'))
        groups = _iter_import_rows(payload)
    else:
        rows = list(csv.DictReader(io.StringIO(text)))
        groups = _iter_import_rows(rows) if rows else []

    if not groups or all(not g[1] for g in groups):
        flash('文件里没有识别到数据行（JSON 需含 cases/bugs/runs 或 tables；CSV 需含表头）', 'warning')
        return redirect(url_for('quality_testing.index'))

    db = get_db()
    tables = {'cases': T_CASES, 'bugs': T_BUGS, 'runs': T_RUNS}
    no_key = {'cases': 'case_no', 'bugs': 'bug_no', 'runs': 'run_no'}
    title_key = {'cases': 'title', 'bugs': 'title', 'runs': 'name'}
    inserted, skipped, truncated = 0, 0, 0
    now = _now()

    for kind, rows in groups:
        if not rows:
            continue
        if len(rows) > settings.MAX_ROWS_PER_TABLE:
            truncated += len(rows) - settings.MAX_ROWS_PER_TABLE
            rows = rows[:settings.MAX_ROWS_PER_TABLE]
        table = tables[kind]
        cols = [f[0] for f in FIELDS[kind]]
        sql = f'INSERT INTO {table} (' + ','.join(cols) + ', created_at, updated_at) VALUES (' + \
              ','.join('?' * len(cols)) + ',?,?)'
        for r in rows:
            if not isinstance(r, dict):
                skipped += 1
                continue
            data = {}
            for c in cols:
                if c == 'case_no' and kind == 'bugs':
                    data[c] = _pick(r, *ALIAS['case_no_rel'])
                    continue
                data[c] = _pick(r, c, *ALIAS.get(c, ()))
            if kind == 'bugs':
                data['bug_status'] = _pick(r, 'bug_status', *ALIAS['bug_status']) or '待处理'
                data['severity'] = _pick(r, 'severity', *ALIAS['severity']) or '一般'
            if kind == 'cases':
                data['exec_status'] = _pick(r, 'exec_status', *ALIAS['exec_status']) or '未执行'
            if not data[no_key[kind]] or not data[title_key[kind]]:
                skipped += 1
                continue
            try:
                db.execute(sql, [data[c] for c in cols] + [now, now])
                inserted += 1
            except Exception:
                skipped += 1
    db.commit()

    msg = f'导入完成：新增 {inserted} 行'
    if skipped:
        msg += f'，跳过 {skipped} 行（缺少编号或标题）'
    if truncated:
        msg += f'，超出单表 {settings.MAX_ROWS_PER_TABLE} 行上限，截断 {truncated} 行'
    _safe_log('导入数据', f'{f.filename}：{msg}')
    flash(msg, 'success' if inserted else 'warning')
    return redirect(url_for('quality_testing.index'))


@blueprint.route('/clear/<kind>', methods=['POST'])
def clear(kind):
    """清空某类数据（仅平台管理员，二次确认由前端 confirm 负责）。"""
    _ensure_tables()
    if not _is_admin():
        flash('只有平台管理员可以清空数据', 'error')
        return redirect(url_for('quality_testing.index', tab=kind))
    if kind not in FIELDS:
        flash('未知的数据类型', 'error')
        return redirect(url_for('quality_testing.index'))
    db = get_db()
    table = {'cases': T_CASES, 'bugs': T_BUGS, 'runs': T_RUNS}[kind]
    n = db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    db.execute(f'DELETE FROM {table}')
    db.commit()
    _safe_log('清空数据', f'{table} 共 {n} 行')
    flash(f'已清空 {n} 条记录', 'success')
    return redirect(url_for('quality_testing.index', tab=kind))
