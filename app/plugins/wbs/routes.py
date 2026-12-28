from plugins.base import make_blueprint
from flask import g, render_template, request, redirect, url_for, flash, send_from_directory, send_file, jsonify, session
from plugins import listkit
import sqlite3
from datetime import datetime, date, timedelta
import os, json, time, random, io, re as _re, threading
from plugin_system import log_operation, get_plugin_db
from version_chain import (demand_version_map, demands_of_version, reconcile_version_status, version_snapshot,
                          _task_demand_no)

blueprint = make_blueprint('wbs', __name__)

# 上传限制：单文件 50MB，单任务最多 10 个附件
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_TASK_ATTACHMENTS = 10
# v17.10.0.4：单条进展上限。进展会整段拼进任务页 HTML，
# 实测一条 350k 字把页面撑到 2.5MB、5MB JSON 也能写进去；超过 5000 字属于放错地方（应走附件）。
MAX_NOTE_CHARS = 5000
_VERSION_PROJECT_LOCK = threading.Lock()

def get_db():
    if 'db' not in g:
        from flask import current_app
        g.db = sqlite3.connect(current_app.config['DATABASE'])
        g.db.row_factory = sqlite3.Row
        g.db.execute('PRAGMA foreign_keys = ON')
    return g.db

@blueprint.teardown_request
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()


@blueprint.before_request
def _guard_missing_project():
    """v17.9.35.1：项目不存在时别让写接口 500。

    触发场景：项目被删后又点了旧链接、书签、iframe 里残留的表单、两个人同时操作。
    以前只有详情页做了兜底，POST 写入会直接撞外键 constraint failed 抛 500；
    这里统一在入口拦一次，给一句人话并回列表。
    """
    pid = (request.view_args or {}).get('pid')
    if not pid or request.endpoint == 'wbs.wbs_project_detail':
        return None
    if get_db().execute('SELECT 1 FROM wbs_projects WHERE id=?', (pid,)).fetchone():
        return None
    flash('这个项目不存在或已被删除，已返回项目列表', 'error')
    return redirect(url_for('wbs.wbs_projects'))


# ============ 权限辅助（v12.5.9：项目成员制） ============
def _wbs_is_admin():
    """管理员 / 平台管理员"""
    return session.get('user_role') in ('admin', 'platform_admin')


def _wbs_actor_names():
    """当前登录人可用于匹配负责人文本的写法：账号 + 显示名。"""
    user = (session.get('username') or '').strip()
    display = (session.get('user_name') or '').strip()
    return {n for n in (user, display) if n}


def _wbs_people(value):
    """owner / participants / task owner / collaborators 的逗号分隔文本 → 人名集合。"""
    names = set()
    for n in str(value or '').replace('，', ',').split(','):
        n = n.strip()
        if n:
            names.add(n)
    return names


def _wbs_is_person(value):
    """当前登录人是否出现在某个逗号分隔人员字段里。
    兼容旧数据里的姓名写法；新数据统一写 username。"""
    return bool(_wbs_people(value) & _wbs_actor_names())


def _wbs_is_project_owner(db, pid):
    """项目负责人判定：owner 字段命中当前账号或显示名。
    管理员/平台管理员恒为 True；未设置负责人的项目只有管理员可管理。"""
    if _wbs_is_admin():
        return True
    if not _wbs_actor_names():
        return False
    p = db.execute('SELECT owner FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    return bool(p and _wbs_is_person(p['owner']))


def _wbs_is_project_participant(db, pid):
    """项目参与人员判定；不含负责人。"""
    if _wbs_is_admin():
        return True
    if not _wbs_actor_names():
        return False
    p = db.execute('SELECT participants FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    return bool(p and _wbs_is_person(p['participants']))


def _wbs_is_project_member(db, pid):
    """项目可见成员：负责人或参与人员。"""
    if _wbs_is_admin():
        return True
    return _wbs_is_project_owner(db, pid) or _wbs_is_project_participant(db, pid)


def _wbs_task_is_owner(task):
    return _wbs_is_person(task['owner'])


def _wbs_task_is_collaborator(task):
    return _wbs_is_person(task['collaborators'])


# v17.9.27：项目操作记录直接复用 workbench 的 operation_logs，不再单独建表。
# 只补 project_id / task_id 两个归属字段；详情仍是原来那条可读文本。
_WBS_FIELD_LABELS = {
    'wbs_code': 'WBS 编号', 'name': '任务名称', 'work_content': '工作内容',
    'owner': '负责人', 'collaborators': '协作/参与人', 'plan_start': '计划开始',
    'plan_end': '计划结束', 'deliverable': '交付标准', 'status': '状态',
    'progress': '进度', 'remark': '备注', 'version_no': '版本号',
    'version_product': '产品', 'task_type': '任务类型', 'demand_no': '需求单号',
}


def _project_log_count(db, pid):
    """本项目 WBS 操作记录总数（与 _project_logs 同口径）。"""
    try:
        return db.execute(
            "SELECT COUNT(*) FROM operation_logs WHERE module='WBS' AND project_id=? "
            "AND action<>'父任务自动汇总'", (pid,)).fetchone()[0]
    except Exception:
        return 0


def _project_logs(db, pid, limit=100):
    """按项目取 WBS 操作记录；父任务自动汇总属于系统噪声，项目页不展示。"""
    try:
        rows = db.execute(
            "SELECT id, action, detail, operator, created_at, task_id "
            "FROM operation_logs WHERE module='WBS' AND project_id=? "
            "AND action<>'父任务自动汇总' ORDER BY id DESC LIMIT ?",
            (pid, int(limit))).fetchall()
    except Exception:
        return []
    out = []
    for r in rows:
        d = dict(r)
        d['operator_name'] = _resolve_display(d.get('operator') or '', db) or (d.get('operator') or '')
        out.append(d)
    return out


@blueprint.route('/wbs/<int:pid>/logs.csv')
def wbs_project_logs_csv(pid):
    """导出本项目操作记录（UTF-8 BOM，Excel 直接打开不乱码）。"""
    import csv
    db = get_db()
    if not _wbs_is_project_member(db, pid):
        return '无权限', 403
    p = db.execute('SELECT name FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not p:
        return '项目不存在', 404
    rows = _project_logs(db, pid, limit=5000)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(['时间', '项目', '动作', '详情', '操作人', '任务ID'])
    for r in rows:
        w.writerow([r.get('created_at') or '', p['name'] or '', r.get('action') or '',
                    r.get('detail') or '', r.get('operator_name') or '',
                    r.get('task_id') or ''])
    data = ('\ufeff' + out.getvalue()).encode('utf-8')
    return send_file(io.BytesIO(data), mimetype='text/csv; charset=utf-8',
                     as_attachment=True, download_name='wbs_%s_logs.csv' % pid)


def _wbs_task_perms(db, task, project_approved=None, project_owner=None):
    """任务级权限（v17.9.2.0）。

    优先级：管理员 > 项目负责人 > 任务负责人 > 任务协作人 > 项目参与人（只读）。
    - 项目负责人：可改项目内任务的结构、内容与执行字段，但不能审批。
    - 任务负责人：只改本人任务的状态、进度和备注，不改工作内容、交付物、结构、计划日期和他人任务。
    - 任务协作人：可看、可登记进展、可上传附件；不改状态/进度、不删附件。
    - 任务负责人即使不在项目参与人名单里，也自动获得该任务的状态/进度/备注权。
    """
    admin = _wbs_is_admin()
    if project_owner is None:
        project_owner = _wbs_is_project_owner(db, task['project_id'])
    if project_approved is None:
        project_approved = _wbs_project_approved(db, task['project_id'])[0]
    task_owner = _wbs_task_is_owner(task)
    collaborator = _wbs_task_is_collaborator(task)
    member = project_owner or _wbs_is_project_participant(db, task['project_id'])
    approved_ok = admin or (project_approved and task['approval_status'] == '已通过')
    return {
        'struct': admin or (project_owner and approved_ok),
        'exec': admin or ((project_owner or task_owner) and approved_ok),
        # 工作内容/交付物标准是任务定义，不是执行反馈：只给项目负责人和管理员
        'content': admin or (project_owner and approved_ok),
        'note': admin or ((project_owner or task_owner or collaborator) and approved_ok),
        'attach': admin or ((project_owner or task_owner or collaborator) and approved_ok),
        'del_attach': admin or ((project_owner or task_owner) and approved_ok),
        'delete': admin or project_owner,
        'download': admin or member or task_owner or collaborator,
        'is_task_owner': task_owner,
        'is_collaborator': collaborator,
        'is_project_owner': project_owner,
    }


def _wbs_project_approved(db, pid):
    """项目审批态校验（v13.0.0.11）：非管理员写任务前，项目本身必须是「已通过」。

    驳回/待审批的项目，其任务可能仍保留此前的「已通过」标记，
    只看任务审批态会让成员继续写入已驳回项目，这里按项目态再兜一层。"""
    p = db.execute('SELECT name, approval_status FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not p:
        return False, '项目不存在'
    st = (p['approval_status'] or '').strip()
    if st != '已通过':
        return False, '项目《%s》当前审批状态为「%s」，任务不可编辑' % (p['name'], st or '未提交')
    return True, ''


_WBS_GROUP_PREFIX_RE = _re.compile(r'【([^】]{1,20})】|\[([^\]]{1,20})\]')


def _wbs_group_tag(name, given=''):
    """v17.8.27.0：组标签。组织里没有独立“组”实体，组由项目名【物理层】这类前缀表达。
    仅用于展示与筛选，不参与权限、审批、统计口径。"""
    given = (given or '').strip()
    if given:
        return given[:20]
    m = _WBS_GROUP_PREFIX_RE.search(name or '')
    if m:
        return ((m.group(1) or m.group(2) or '').strip())[:20]
    return ''


def _fmt_date(v):
    """日期归一化（v12.7.6 多格式容错）：任意常见格式 → YYYY-MM-DD；无法解析返回 None。

    支持：
    - datetime / date 对象
    - Excel 数值日期序列号（1900 系，如 45701）
    - 字符串：2026-11-05 / 2026/11/05 / 2026.11.05 / 2026年11月5日 /
      20261105 / 2026-11-05 10:30（自动截取日期部分）
    非法值（如 2026-13-99、abc）返回 None，由调用方给出明确错误提示。
    """
    from datetime import datetime, date, timedelta
    if isinstance(v, datetime):
        return v.strftime('%Y-%m-%d')
    if isinstance(v, date):
        return v.strftime('%Y-%m-%d')
    if isinstance(v, (int, float)):
        try:
            return (date(1899, 12, 30) + timedelta(days=int(v))).strftime('%Y-%m-%d')
        except Exception:
            return None
    s = str(v or '').strip().strip('\'"').strip()
    if not s:
        return None
    if _re.fullmatch(r'\d{8}', s):  # 20261105
        try:
            return date(int(s[0:4]), int(s[4:6]), int(s[6:8])).strftime('%Y-%m-%d')
        except Exception:
            return None
    # 年在前：2026-11-05 / 2026/11/05 / 2026.11.05 / 2026年11月5日 / 2026-11-5
    m = _re.search(r'(\d{4})\s*[-/年月.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})(?:日)?', s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime('%Y-%m-%d')
        except Exception:
            return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y/%m/%d %H:%M:%S', '%Y/%m/%d'):
        try:
            return datetime.strptime(s, fmt).strftime('%Y-%m-%d')
        except Exception:
            continue
    # 美式 MM/DD/YYYY（避免歧义：仅在年月无法匹配时尝试）
    m = _re.fullmatch(r'(\d{1,2})/(\d{1,2})/(\d{4})', s)
    if m and 1 <= int(m.group(1)) <= 12:
        try:
            return date(int(m.group(3)), int(m.group(1)), int(m.group(2))).strftime('%Y-%m-%d')
        except Exception:
            return None
    return None


def _all_active_users(db):
    """平台所有启用用户（供负责人/参与人员多选下拉）"""
    return db.execute(
        'SELECT username, display_name FROM users WHERE is_active=1 ORDER BY username').fetchall()


# ============ 回收站（v12.5.14：快照式，保留7天自动清空） ============
RECYCLE_DAYS = 7

def _init_recycle_tables():
    db = get_db()
    db.execute('CREATE TABLE IF NOT EXISTS wbs_recycle ('
               'id INTEGER PRIMARY KEY AUTOINCREMENT, obj_type TEXT NOT NULL, obj_id INTEGER NOT NULL, '
               'name TEXT NOT NULL, snapshot TEXT NOT NULL, file_dir TEXT DEFAULT \'\', '
               'operator TEXT DEFAULT \'\', deleted_at TEXT, expire_at TEXT)')

def _recycle_root():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'recycle_files')

def _recycle_cleanup():
    """惰性清理：删除已过期回收站记录及其附件文件（访问回收站时调用）"""
    db = get_db()
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    rows = db.execute('SELECT id, file_dir FROM wbs_recycle WHERE expire_at <= ?', (now,)).fetchall()
    for r in rows:
        _rm_recycle_files(r['id'])
        db.execute('DELETE FROM wbs_recycle WHERE id=?', (r['id'],))
    if rows:
        db.commit()
    return len(rows)

def _insert_recycle(db, obj_type, obj_id, name, snapshot, operator):
    now = datetime.now()
    expire = (now + timedelta(days=RECYCLE_DAYS)).strftime('%Y-%m-%d %H:%M:%S')
    db.execute('INSERT INTO wbs_recycle (obj_type,obj_id,name,snapshot,file_dir,operator,deleted_at,expire_at) VALUES (?,?,?,?,?,?,?,?)',
               (obj_type, obj_id, name, json.dumps(snapshot, ensure_ascii=False), '', operator,
                now.strftime('%Y-%m-%d %H:%M:%S'), expire))
    rid = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    db.execute('UPDATE wbs_recycle SET file_dir=? WHERE id=?', (f'r{rid}', rid))
    return rid

def _move_attachments_to_recycle(db, task_ids, rid):
    """把任务附件物理移到 recycle_files/r{rid}/wbs/，attachment_path 原样留在快照里"""
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads', 'wbs')
    dst = os.path.join(_recycle_root(), f'r{rid}', 'wbs')
    os.makedirs(dst, exist_ok=True)
    moved = 0
    for tid in task_ids:
        row = db.execute('SELECT attachment_path FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
        if not row or not row['attachment_path']:
            continue
        for f in (row['attachment_path'] or '').split(';'):
            f = f.strip()
            if not f:
                continue
            base = os.path.basename(f.replace('\\', '/'))
            sp = os.path.join(src, base)
            if os.path.exists(sp):
                try:
                    os.replace(sp, os.path.join(dst, base))
                    moved += 1
                except OSError:
                    pass
    return moved

def _restore_attachments(rid):
    """把回收站 r{rid}/wbs/ 的文件移回 uploads/wbs/"""
    src = os.path.join(_recycle_root(), f'r{rid}', 'wbs')
    dst = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads', 'wbs')
    os.makedirs(dst, exist_ok=True)
    n = 0
    if os.path.isdir(src):
        for f in os.listdir(src):
            try:
                os.replace(os.path.join(src, f), os.path.join(dst, f))
                n += 1
            except OSError:
                pass
    return n

def _rm_recycle_files(rid):
    d = os.path.join(_recycle_root(), f'r{rid}')
    if os.path.isdir(d):
        import shutil
        shutil.rmtree(d, ignore_errors=True)

def _insert_dup_rows(db, table, rows):
    """按原 id 原样插回快照行（复用原 id，父行已先插入保证外键）"""
    for row in rows:
        cur = db.execute(f'SELECT id FROM {table} WHERE id=?', (row['id'],)).fetchone()
        if cur:
            raise RuntimeError(f'{table}#{row["id"]} 原ID已被占用，无法自动恢复')
        cols = [c for c in row.keys()]
        db.execute(f'INSERT INTO {table} (%s) VALUES (%s)' % (','.join(cols), ','.join('?' * len(cols))),
                   [row[c] for c in cols])


# ============================================================
def _user_disp_map(db):
    """v13.0.0.31：一次查出全部用户显示名并挂在请求上下文上。
    此前每渲染一行任务都要单独查一次 users 表，2000 行的项目详情页就是 2000 次查询。"""
    m = getattr(g, '_wbs_user_disp_map', None)
    if m is None:
        try:
            m = {r['username']: (r['display_name'] or r['username'])
                 for r in db.execute('SELECT username, display_name FROM users').fetchall()}
        except Exception:
            m = {}
        g._wbs_user_disp_map = m
    return m


def _resolve_display(text, db=None):
    """登录名串（逗号分隔）→ 显示名串；查不到的登录名原样保留（v12.7.7）"""
    if not text:
        return text
    names = [x.strip() for x in str(text).split(',') if x.strip()]
    if not names:
        return text
    m = _user_disp_map(db or get_db())
    if not m:
        return text
    return ','.join(m.get(n, n) for n in names)


def _to_username_info(text):
    """人名/账号 → (username, 状态)。状态：empty / account / display / multi / unmatched
    v13.0.0.13：把自由文本负责人规范化为平台账号，供存档与个人待办按人聚合。
    规则：① 已是 username 直接返回（幂等）② display_name 唯一命中才转 ③ 多义/未命中原样返回（不猜）
    安全边界：含顿号/逗号视为多人填写不转；deleted=1 不参与匹配；停用账号照常匹配（保留历史事实）"""
    raw = (text or '').strip()
    if not raw:
        return raw, 'empty'
    if any(ch in raw for ch in ('，', ',', '、', ';', '；', '/')):
        return raw, 'multi'
    # v13.0.0.13 兼容加固：查库失败（老库缺 deleted 列 / 表不存在 / 连接异常）时
    # 一律降级为「按原文保存」，绝不阻断导入与新建——导入失败比负责人没转换严重得多
    try:
        db = get_db()
        row = db.execute('SELECT username FROM users WHERE username=? AND COALESCE(deleted,0)=0',
                         (raw,)).fetchone()
        if row:
            return row['username'], 'account'
        rows = db.execute('SELECT username FROM users WHERE display_name=? AND COALESCE(deleted,0)=0',
                          (raw,)).fetchall()
    except Exception:
        return raw, 'unmatched'
    if len(rows) == 1:
        return rows[0]['username'], 'display'
    return raw, 'unmatched'


def _to_username(text):
    """_to_username_info 的简化包装，返回转换后的 username 字符串"""
    return _to_username_info(text)[0]


def _collab_text(text):
    """协作/支撑（v17.9.32.0）：按用户要求只作自由文本，不再强制转成账号。
    保留原文，仅统一分隔符并去重；命中的账号在展示时会回填显示名。"""
    raw = (text or '').strip()
    if not raw:
        return ''
    parts = [x.strip() for x in _re.split(r'[,，、;；/]+', raw) if x.strip()]
    out = []
    for part in parts:
        if part not in out:
            out.append(part)
    return '、'.join(out)


def _to_usernames_multi(text):
    """多人文本 → 逗号分隔账号串；未匹配的原文保留，不阻断保存。"""
    raw = (text or '').strip()
    if not raw:
        return ''
    parts = [x.strip() for x in _re.split(r'[,，、;；/]+', raw) if x.strip()]
    out = []
    for part in parts:
        name, _ = _to_username_info(part)
        name = (name or part).strip()
        if name and name not in out:
            out.append(name)
    return ','.join(out)


def _with_owner_disp(row):
    """任务行 → dict + owner_disp（预警看板负责人列显示名）"""
    d = dict(row)
    d['owner_disp'] = _resolve_display(row['owner'])
    # 老版自动任务用 DO-xxx-T01 当编号、没写 demand_no；这里回填单号，保证可跳需求工单。
    if not (d.get('demand_no') or '').strip():
        m = _re.match(r'^((?:DO|DT)-\d{8}-\d+)-T\d+$', (d.get('wbs_code') or '').strip())
        if m:
            d['demand_no'] = m.group(1)
    return d


# ===== v13.0.0.13 跨插件「我的待办」契约（平台侧按需发现，未实现即跳过） =====
# 契约：插件 routes 模块实现 my_todos(db, username) -> list[dict]
# 每个 dict：title / url / due / level(overdue|soon|near|later|none) / status
# 平台不规定排序，各插件区块内自排。
TODO_LEVEL_ORDER = {'overdue': 0, 'soon': 1, 'near': 2, 'later': 3, 'none': 4}


def _todo_days_left(plan_end, today):
    """plan_end → 距今天数（负数=已逾期）；无法解析返回 None"""
    s = str(plan_end or '').strip()
    if not s:
        return None
    m = _re.match(r'(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})', s)
    if not m:
        return None
    try:
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return (d - today).days


def _owner_aliases(db, u):
    """一个用户可能出现在 owner 字段的写法：账号 + 显示名。

    v13.0.0.14：存量任务负责人很多还是人名（没跑过迁移脚本），
    只按账号精确匹配会让这些人的待办全部为空。这里把两种写法都收进来，
    不要求用户先做数据转换也能看到自己的任务。
    """
    names = {u}
    try:
        rows = db.execute(
            "SELECT username, display_name FROM users "
            "WHERE username=? OR display_name=?", (u, u)).fetchall()
        for r in rows:
            un = (r['username'] or '').strip()
            dn = (r['display_name'] or '').strip()
            if un:
                names.add(un)
            if dn:
                names.add(dn)
    except Exception:
        # 用户表不可用时退回只用账号匹配
        pass
    return [n for n in names if n]


def my_todos(db, username):
    """我负责的、尚未完成的 WBS 任务（跨项目）。

    v16.0.8.3：待办口径回到「负责人 + 未完成」，不再要求审批已通过。
    待审批 / 已驳回的任务仍然挂在负责人名下，必须让他在工作台看到；
    审批状态作为附加字段展示，避免把「待审批」误认为「未开始」。
    不限 7 天窗口 —— 逾期永不消失、完成才消失。

    v17.9.37.1：父任务负责人也要进待办。以前只取「没有子任务」的行，项目负责人把
    WBS 拆成父子后自己挂在父任务上，工作台反而显示“没有指派给你的任务”。
    现在改成「自己负责的最上层」：上一级父任务也归自己时，子行并入父行，
    只留一行汇总，避免同一个项目冒出三层重复提醒。
    """
    u = (username or '').strip()
    if not u:
        return []
    aliases = _owner_aliases(db, u)
    owner_where = ' OR '.join(['t.owner = ?'] * len(aliases))
    parent_owner_where = ' OR '.join(['up.owner = ?'] * len(aliases))
    today = date.today()
    rows = db.execute(
        "SELECT t.id, t.project_id, t.wbs_code, t.name, t.work_content, "
        "       t.status, t.approval_status, t.plan_end, t.progress, "
        "       COALESCE(p.name,'') AS project_name, "
        "       (SELECT COUNT(*) FROM wbs_tasks c WHERE c.parent_id = t.id) AS child_total, "
        "       (SELECT COUNT(*) FROM wbs_tasks c WHERE c.parent_id = t.id "
        "          AND c.status = '已完成') AS child_done "
        "FROM wbs_tasks t LEFT JOIN wbs_projects p ON p.id = t.project_id "
        "WHERE (%s) "
        "  AND t.status NOT IN ('已完成','已取消') "
        # v17.9.37.1：上一级父任务也归自己时，这一行并进父行，只保留最上层那一条。
        "  AND NOT EXISTS (SELECT 1 FROM wbs_tasks up "
        "                  WHERE up.id = t.parent_id AND (%s))" % (owner_where, parent_owner_where),
        tuple(aliases) * 2).fetchall()

    items = []
    for r in rows:
        days = _todo_days_left(r['plan_end'], today)
        if days is None:
            level = 'none'
        elif days < 0:
            level = 'overdue'
        elif days <= 3:
            level = 'soon'
        elif days <= 7:
            level = 'near'
        else:
            level = 'later'
        approval = r['approval_status'] or ''
        child_total = r['child_total'] or 0
        child_done = r['child_done'] or 0
        if child_total:
            # 父任务不自己动手，负责把子任务推到完成
            action = '汇总推进 · 子任务 %d/%d' % (child_done, child_total)
            if approval == '待审批':
                action = '等待审批 · 子任务 %d/%d' % (child_done, child_total)
            elif approval == '已驳回':
                action = '补正后重提 · 子任务 %d/%d' % (child_done, child_total)
        elif approval == '待审批':
            action = '等待审批'
        elif approval == '已驳回':
            action = '补正后重提'
        else:
            action = '推进任务'
        items.append({
            'id': r['id'],
            'title': r['name'] or '',
            'project': r['project_name'],
            'code': r['wbs_code'] or '',
            'wbs_code': r['wbs_code'] or '',
            'action': action,
            'status': r['status'] or '',
            'approval_status': approval,
            'progress': r['progress'],
            'due': str(r['plan_end'] or ''),
            'days_left': days,
            'level': level,
            # 与「到期预警」同一跳转：进项目详情并定位高亮该任务行
            'url': '/wbs/%d?task_highlight=%d' % (r['project_id'], r['id']),
        })
    # v17.10.0.3：别人提交了「完成申请」，项目负责人 / 管理员要在工作台看到审批待办。
    # 口径刻意做简单：只按 done_req='待审批' 捞一次，不做计时、不做升级提醒。
    is_admin = session.get('user_role') in ('admin', 'platform_admin')
    try:
        pend_done = db.execute(
            "SELECT t.id, t.project_id, t.wbs_code, t.name, t.plan_end, t.done_req_by, "
            "       COALESCE(p.name,'') AS project_name, COALESCE(p.owner,'') AS project_owner "
            "FROM wbs_tasks t LEFT JOIN wbs_projects p ON p.id = t.project_id "
            "WHERE t.done_req = '待审批' ORDER BY t.id DESC LIMIT 100").fetchall()
    except Exception:
        pend_done = []
    for r in pend_done:
        owners = [x.strip() for x in (r['project_owner'] or '').replace('，', ',').split(',') if x.strip()]
        if not (is_admin or any(a in owners for a in aliases)):
            continue
        items.append({
            'id': 'd%d' % r['id'], 'title': r['name'] or ('任务 #%d' % r['id']),
            'project': r['project_name'] or 'WBS 任务', 'code': r['wbs_code'] or '',
            'wbs_code': r['wbs_code'] or '', 'action': '审批完成申请',
            'status': '进行中', 'approval_status': '完成待审', 'progress': 95,
            'due': str(r['plan_end'] or ''), 'days_left': None, 'level': 'soon',
            'url': '/wbs/%d?task_highlight=%d' % (r['project_id'], r['id']),
        })
    # v17.8.22：管理员是审批责任人，但原来待办只认“负责人=自己”，导致待审批的项目/任务
    # 在工作台上看不到，得自己翻列表。这里给管理员补上审批待办。
    if session.get('user_role') in ('admin', 'platform_admin'):
        for r in db.execute(
                "SELECT id, name, start_date, end_date, owner FROM wbs_projects "
                "WHERE approval_status='待审批' ORDER BY id DESC").fetchall():
            items.append({
                'id': 'p%d' % r['id'], 'title': r['name'] or ('项目 #%d' % r['id']),
                'project': 'WBS 项目', 'code': '', 'wbs_code': '',
                'action': '审批项目', 'status': '待审批', 'approval_status': '待审批',
                'progress': 0, 'due': '', 'days_left': None, 'level': 'soon',
                'url': '/wbs?highlight=project-%d' % r['id'],
            })
        for r in db.execute(
                "SELECT t.id, t.project_id, t.wbs_code, t.name, t.plan_end, "
                "       COALESCE(p.name,'') AS project_name "
                "FROM wbs_tasks t LEFT JOIN wbs_projects p ON p.id=t.project_id "
                "WHERE t.approval_status='待审批' ORDER BY t.id DESC LIMIT 50").fetchall():
            items.append({
                'id': 't%d' % r['id'], 'title': r['name'] or ('任务 #%d' % r['id']),
                'project': r['project_name'] or 'WBS 任务', 'code': r['wbs_code'] or '',
                'wbs_code': r['wbs_code'] or '', 'action': '审批任务',
                'status': '待审批', 'approval_status': '待审批', 'progress': 0,
                'due': '', 'days_left': None, 'level': 'soon',
                'url': '/wbs/%d?task_highlight=%d' % (r['project_id'], r['id']),
            })
    items.sort(key=lambda x: (TODO_LEVEL_ORDER.get(x['level'], 9),
                              x['days_left'] if x['days_left'] is not None else 9999,
                              x['id']))
    return items


@blueprint.route('/wbs/version-delivery')
def version_delivery():
    """版本交付子页：按「产品 + 版本」汇总 WBS 任务，并在这里发起版本转测。

    v17.8.7：版本不再挂在计划上，任务按「跟随需求 / 指定版本 / 不关联」生效；
    汇总页只读，转测动作由本页发起，交棒给部门测试。
    """
    db = get_db()
    raw = (request.args.get('version') or '').strip()
    product = (request.args.get('product') or '').strip()
    ver = raw
    if '|' in raw:
        product, ver = raw.split('|', 1)
        product, ver = product.strip(), ver.strip()
    all_versions = _version_options()
    products = sorted({(v['product_code'] or '') for v in all_versions})
    if ver and not product:
        matched = [v for v in all_versions if v['version_no'] == ver]
        if len(matched) == 1:
            product = matched[0]['product_code'] or ''
    if product and product not in products:
        products.append(product)
    rows = db.execute('''SELECT t.*, p.name AS project_name,
                                p.version_no AS project_version_no,
                                p.version_product AS project_version_product,
                                COALESCE(p.group_tag,'') AS project_group_tag
                         FROM wbs_tasks t
                         LEFT JOIN wbs_projects p ON p.id = t.project_id
                         ORDER BY t.project_id, t.sort_order, t.id''').fetchall()
    dmap = demand_version_map([(dict(r).get('demand_no') or '') for r in rows])
    row_dicts = {x['id']: dict(x) for x in rows}
    group_filter = (request.args.get('group') or '').strip()
    tasks = []
    for r in rows:
        d = dict(r)
        eff_no, eff_product = _effective_task_version(d, dmap, row_dicts)
        if not eff_no:
            continue
        if ver and eff_no != ver:
            continue
        if ver and product and eff_product != product:
            continue
        d['owner_disp'] = _resolve_display(d.get('owner') or '')
        d['version_no'] = eff_no
        d['version_product'] = eff_product
        d['version_mode'] = (d.get('version_mode') or 'demand').strip()
        d['version_inherited'] = (d['version_mode'] == 'demand' and bool(d.get('demand_no')))
        d['group_key'] = '%s|%s' % (eff_product, eff_no)
        # v17.8.27.0：组标签只来自“项目名”所在的一组，不单独建组实体。
        d['group_tag'] = (d.get('project_group_tag') or '').strip()
        d['group_disp'] = d['group_tag'] or '未标组'
        d['demand_eff'] = _task_demand_no(d, row_dicts) or (d.get('demand_no') or '')
        tasks.append(d)
    # 组筛选（只影响列表与矩阵，不影响转测门禁口径）
    version_tasks = list(tasks)
    all_group_opts = sorted({t['group_tag'] for t in tasks if t['group_tag']})
    has_untagged = any(not t['group_tag'] for t in tasks)
    if group_filter == '__none__':
        tasks = [t for t in tasks if not t['group_tag']]
    elif group_filter:
        tasks = [t for t in tasks if t['group_tag'] == group_filter]
    grouped = {}
    for t in tasks:
        grouped.setdefault(t['group_key'], []).append(t)
    # v17.8.3.2：按「版本组」分页，避免 18 个版本 / 210 行一次性铺开；
    # 同一版本不会被拆到两页，筛选逻辑保持不变。
    try:
        page = max(int(request.args.get('page') or 1), 1)
    except (TypeError, ValueError):
        page = 1
    page_size = 6
    all_keys = list(grouped.keys())
    total_versions = len(all_keys)
    total_tasks = len(tasks)
    pages = max((total_versions + page_size - 1) // page_size, 1)
    page = min(page, pages)
    page_keys = all_keys[(page - 1) * page_size: page * page_size]
    page_grouped = {k: grouped[k] for k in page_keys}
    page_tasks = [t for k in page_keys for t in grouped[k]]
    stats = {}
    for key, items in page_grouped.items():
        stats[key] = {
            'total': len(items),
            'done': sum(1 for x in items if x.get('status') == '已完成' or (x.get('progress') or 0) >= 100),
            'build': sum(1 for x in items if x.get('task_type') == '构建'),
            'smoke': sum(1 for x in items if x.get('task_type') == '冒烟'),
            'transfer': sum(1 for x in items if x.get('task_type') == '转测准备'),
        }
    # v17.8.27.0：需求×组 覆盖矩阵（只读）。行=本版本需求，列=有任务的专业组。
    # 无“声明参与组”概念，系统不知道“应该有几个组”，所以单组覆盖只做浅橙提示，不拦转测。
    matrix = None
    matrix_untasked = 0
    if ver:
        try:
            dem_rows = demands_of_version(ver, product)
        except Exception:
            dem_rows = []
        dem_titles = {str(x.get('no') or ''): (x.get('title') or '') for x in dem_rows}
        cell_map = {}
        for t in version_tasks:
            dno = t.get('demand_eff') or ''
            if not dno:
                continue
            gname = t['group_disp']
            cell = cell_map.setdefault(dno, {}).setdefault(gname, {'total': 0, 'done': 0})
            cell['total'] += 1
            if t.get('status') == '已完成' or (t.get('progress') or 0) >= 100:
                cell['done'] += 1
        m_groups = sorted({g for cells in cell_map.values() for g in cells})
        # 组筛选只收敛展示列；“单组覆盖”仍按全量判断，避免筛完以后所有行都被误标成单组。
        if group_filter:
            m_groups = [g for g in m_groups if g == (group_filter if group_filter != '__none__' else '未标组')]
        m_rows = []
        for dno in sorted(cell_map.keys(), key=lambda x: (len(x), x)):
            cells = cell_map[dno]
            total = sum(c['total'] for c in cells.values())
            done = sum(c['done'] for c in cells.values())
            m_rows.append({
                'demand_no': dno,
                'title': dem_titles.get(dno, '') or '（需求标题未取到）',
                'cells': cells,
                'groups': len(cells),
                'total': total, 'done': done,
                'pct': int(done * 100 / total) if total else 0,
                # 全部项目都还没标组时，单列“未标组”不代表覆盖面窄，不标橙，避免误报。
                'single': (len(cells) == 1 and '未标组' not in cells),
            })
        matrix_untasked = len([d for d in dem_titles if d not in cell_map])
        matrix = {'rows': m_rows, 'groups': m_groups,
                  'single_count': sum(1 for x in m_rows if x['single'])}
    chain = None
    version_status = ''
    if ver:
        reconcile_version_status(ver, product)
        chain = version_snapshot(ver, product)
        try:
            vrow = get_plugin_db('version_plan').execute(
                'SELECT status FROM version_plan_versions WHERE version_no=? AND COALESCE(product_code,"")=?',
                (ver, product)).fetchone()
            version_status = (vrow['status'] or '') if vrow else ''
        except Exception:
            version_status = ''
    return render_template('wbs_version_delivery.html', active='wbs', versions=all_versions,
                           products=products,
                           current_version=ver, current_product=product,
                           current_key=('%s|%s' % (product, ver)) if ver else '',
                           tasks=page_tasks, grouped=page_grouped, stats=stats,
                           page=page, pages=pages, total_versions=total_versions,
                           total_tasks=total_tasks, page_size=page_size,
                           chain=chain, version_status=version_status,
                           group_options=all_group_opts, current_group=group_filter,
                           has_untagged=has_untagged, matrix=matrix,
                           matrix_untasked=matrix_untasked)


@blueprint.route('/wbs/version-transfer', methods=['POST'])
def wbs_version_transfer():
    """v17.8.12.0：WBS 不再单独创建测试任务，统一跳到部门测试新建页。"""
    product = (request.form.get('product') or '').strip()
    ver = (request.form.get('version') or '').strip()
    return redirect(url_for('dept_testing.task_new', product=product, version=ver))



@blueprint.route('/wbs', strict_slashes=False)
def wbs_projects():
    from datetime import date, timedelta
    db = get_db()
    # v12.7.2 性能优化：批量统计任务数，消除 N+1 子查询
    rows = db.execute('SELECT p.* FROM wbs_projects p ORDER BY p.id DESC').fetchall()
    counts = db.execute('''SELECT project_id,
        COUNT(*) AS task_count
        FROM wbs_tasks GROUP BY project_id''').fetchall()
    count_map = {r['project_id']: r['task_count'] for r in counts}
    # v17.8.24.0：按产品归拢、同产品内新版本在前；补「已完成 / 应完成」用于进度条。
    # 叶子任务口径：下面不再挂子任务的任务（parent_id=0 不等于叶子，平铺的项目里全部任务都是叶子）；
    # 只算审批通过的具体任务，与到期预警口径一致。
    all_tasks = db.execute('SELECT id, project_id, parent_id, status, approval_status FROM wbs_tasks').fetchall()
    parent_ids = {t['parent_id'] for t in all_tasks if t['parent_id']}
    prog = {}
    for t in all_tasks:
        if t['id'] in parent_ids or t['approval_status'] != '已通过' or t['status'] == '已取消':
            continue
        cur = prog.setdefault(t['project_id'], [0, 0])
        cur[0] += 1
        if t['status'] == '已完成':
            cur[1] += 1

    def _ver_key(v):
        try:
            return tuple(int(x) for x in (v or '0').split('.')[:4])
        except Exception:
            return (0,)
    rows = sorted(rows, key=lambda r: ((r['version_product'] or r['product_code'] or '~').lower(),
                                       tuple(-x for x in _ver_key(r['version_no']))))
    group_filter = (request.args.get('group') or '').strip()
    group_options = sorted({(r['group_tag'] or _wbs_group_tag(r['name'], '')) for r in rows
                            if (r['group_tag'] or _wbs_group_tag(r['name'], ''))})
    rows = [dict(r, group_tag=(r['group_tag'] or _wbs_group_tag(r['name'], '')),
                 task_count=count_map.get(r['id'], 0),
                 leaf_count=prog.get(r['id'], [0, 0])[0], done_count=prog.get(r['id'], [0, 0])[1],
                 product_disp=(r['version_product'] or r['product_code'] or ''),
                 owner_disp=_resolve_display(r['owner']), participants_disp=_resolve_display(r['participants'])) for r in rows]
    if group_filter == '__none__':
        rows = [r for r in rows if not r['group_tag']]
    elif group_filter:
        rows = [r for r in rows if r['group_tag'] == group_filter]
    # v17.9.13.0：全平台待审批总览的 WBS 卡片直接落到“有待审批项目/任务”的列表，
    # 不让管理员进了插件还要自己找。只收敛行，不改任何审批状态。
    approval_filter = (request.args.get('approval') or '').strip()
    if approval_filter == 'pending':
        pending_pids = {r['project_id'] for r in db.execute(
            "SELECT DISTINCT project_id FROM wbs_tasks WHERE approval_status='待审批'").fetchall()}
        pending_pids |= {r['id'] for r in db.execute(
            "SELECT id FROM wbs_projects WHERE approval_status='待审批'").fetchall()}
        rows = [r for r in rows if r['id'] in pending_pids or (r['approval_status'] or '') == '待审批']
    # v17.9.1.1：项目列表按「完成月份」筛选。
    # 口径：项目结束日期的年月（end_date 就是项目计划完成日）；没有结束日期的归入「未排期」。
    # 全部月份仍保留原「按产品归拢」顺序；选了月份只收敛行，不改分组口径。
    def _month_of(r):
        end = (r.get('end_date') or '').strip()
        if len(end) >= 7 and end[4] == '-' and end[:4].isdigit() and end[5:7].isdigit():
            return end[:7]
        return ''
    all_count = len(rows)
    # v17.9.37.0：项目列表补关键词搜索（名称/产品/版本/负责人/组标签）。
    # 项目数在几十到几百量级，关键词在内存里收；但「命中多少条」必须按筛选后的结果算。
    kw = (request.args.get('q') or '').strip().lower()
    if kw:
        rows = [r for r in rows if kw in ' '.join([
            (r.get('name') or ''), (r.get('product_code') or ''), (r.get('version_product') or ''),
            (r.get('version_no') or ''), (r.get('owner') or ''), (r.get('participants') or ''),
            (r.get('group_tag') or '')]).lower()]

    month_counts = {}
    for r in rows:
        r['complete_month'] = _month_of(r)
        key = r['complete_month']
        month_counts[key] = month_counts.get(key, 0) + 1
    month_filter = (request.args.get('month') or '').strip()
    if month_filter and month_filter != '__none__' and month_filter not in month_counts:
        month_filter = ''  # 手工传入不存在的月份时回到全部，避免空白页
    if month_filter == '__none__':
        rows = [r for r in rows if not r['complete_month']]
    elif month_filter:
        rows = [r for r in rows if r['complete_month'] == month_filter]
    matched_count = len(rows)
    month_options = [{'key': k, 'label': '%s年%s月' % (k[:4], k[5:7]), 'count': v}
                      for k, v in sorted(month_counts.items(), reverse=True) if k]
    if month_counts.get(''):
        month_options.append({'key': '__none__', 'count': month_counts[''], 'label': '未排期'})
    # 预警统计
    today = date.today().isoformat()
    soon3 = (date.today() + timedelta(days=3)).isoformat()
    soon7 = (date.today() + timedelta(days=7)).isoformat()
    # 口径与预警看板统一：只统计「叶子任务」（下面不再挂子任务），待审批/已驳回不纳入。
    # v17.8.25.0：原口径用 parent_id>0 当任务级，三层以上时二层父任务也被算成任务，
    # 逾期数会把父任务和它的子任务各算一遍，这里改成「没有子任务」才是任务。
    _leaf = ' AND NOT EXISTS (SELECT 1 FROM wbs_tasks c WHERE c.parent_id=t.id)'
    overdue = db.execute("SELECT COUNT(*) FROM wbs_tasks t WHERE t.plan_end IS NOT NULL AND t.plan_end!='' AND t.plan_end<? AND t.status NOT IN ('已完成','已取消') AND t.approval_status='已通过'"
                         + _leaf, (today,)).fetchone()[0]
    due3 = db.execute("SELECT COUNT(*) FROM wbs_tasks t WHERE t.plan_end>=? AND t.plan_end<=? AND t.status NOT IN ('已完成','已取消') AND t.approval_status='已通过'"
                      + _leaf, (today, soon3)).fetchone()[0]
    due7 = db.execute("SELECT COUNT(*) FROM wbs_tasks t WHERE t.plan_end>? AND t.plan_end<=? AND t.status NOT IN ('已完成','已取消') AND t.approval_status='已通过'"
                      + _leaf, (soon3, soon7)).fetchone()[0]
    return render_template('wbs_projects.html', rows=rows, overdue=overdue, due3=due3, due7=due7,
                           today=today, group_options=group_options, current_group=group_filter,
                           month_options=month_options, current_month_filter=month_filter,
                           this_month=date.today().strftime('%Y-%m'), all_count=all_count,
                           matched_count=matched_count, kw=kw)


@blueprint.route('/wbs/alerts')
def wbs_alerts():
    """跨项目到期预警看板（支持“我的 / 全系统”切换）"""
    from datetime import date, timedelta
    db = get_db()
    today = date.today()
    today_s = today.isoformat()
    soon3 = (today + timedelta(days=3)).isoformat()
    soon7 = (today + timedelta(days=7)).isoformat()
    scope = (request.args.get('scope') or 'global').strip()
    if scope not in ('mine', 'global'):
        scope = 'global'
    # 逾期（只统计任务级审批通过的任务，待审批/已驳回的不纳入预警）
    overdue = [_with_owner_disp(r) for r in db.execute('''SELECT t.*, p.name as project_name, p.id as project_id FROM wbs_tasks t
        JOIN wbs_projects p ON t.project_id=p.id
        WHERE t.plan_end!='' AND t.plan_end<? AND t.status NOT IN ('已完成','已取消')
          AND NOT EXISTS (SELECT 1 FROM wbs_tasks c WHERE c.parent_id=t.id)
          AND t.approval_status='已通过'
        ORDER BY t.plan_end ASC''', (today_s,)).fetchall()]
    # 3天内
    due3 = [_with_owner_disp(r) for r in db.execute('''SELECT t.*, p.name as project_name, p.id as project_id FROM wbs_tasks t
        JOIN wbs_projects p ON t.project_id=p.id
        WHERE t.plan_end>=? AND t.plan_end<=? AND t.status NOT IN ('已完成','已取消')
          AND NOT EXISTS (SELECT 1 FROM wbs_tasks c WHERE c.parent_id=t.id)
          AND t.approval_status='已通过'
        ORDER BY t.plan_end ASC''', (today_s, soon3)).fetchall()]
    # 7天内
    due7 = [_with_owner_disp(r) for r in db.execute('''SELECT t.*, p.name as project_name, p.id as project_id FROM wbs_tasks t
        JOIN wbs_projects p ON t.project_id=p.id
        WHERE t.plan_end>? AND t.plan_end<=? AND t.status NOT IN ('已完成','已取消')
          AND NOT EXISTS (SELECT 1 FROM wbs_tasks c WHERE c.parent_id=t.id)
          AND t.approval_status='已通过'
        ORDER BY t.plan_end ASC''', (soon3, soon7)).fetchall()]
    me = (session.get('username') or '').strip()
    me_name = (session.get('user_name') or '').strip()
    if scope == 'mine':
        def _is_mine(t):
            owners = [x.strip() for x in (t.get('owner') or '').split(',') if x.strip()]
            return bool(owners) and (me in owners or me_name in owners)
        overdue = [t for t in overdue if _is_mine(t)]
        due3 = [t for t in due3 if _is_mine(t)]
        due7 = [t for t in due7 if _is_mine(t)]
    return render_template('wbs_alerts.html', overdue=overdue, due3=due3, due7=due7,
                           today=today_s, scope=scope, me_name=me_name or me)


@blueprint.route('/wbs/add', methods=['GET', 'POST'])
def wbs_project_add():
    db = get_db()
    admins = db.execute("SELECT username, display_name FROM users WHERE role IN ('admin','platform_admin') AND is_active=1 ORDER BY username").fetchall()
    users = _all_active_users(db)
    if request.method == 'POST':
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        is_admin = session.get('user_role') in ('admin', 'platform_admin')
        approval_status = '已通过' if is_admin else '待审批'
        approver = '' if is_admin else (request.form.get('approver') or '').strip()
        # v12.5.26 漏洞修复：普通用户提交审批必须选择审批人（后端强校验，防止绕过表单直建）
        if not is_admin and not approver:
            flash('请选择审批管理员', 'error')
            return redirect(url_for('wbs.wbs_projects'))
        # v12.5.26 漏洞修复：日期格式强校验（YYYY-MM-DD 且为真实日期）
        for f in ('start_date', 'end_date'):
            v = (request.form.get(f) or '').strip()
            if v:
                try:
                    datetime.strptime(v, '%Y-%m-%d')
                except ValueError:
                    flash(f'{f} 日期格式无效，应为 YYYY-MM-DD', 'error')
                    return redirect(url_for('wbs.wbs_projects'))
        owner_list = [x.strip() for x in request.form.getlist('owner') if x.strip()]
        participants_list = [x.strip() for x in request.form.getlist('participants') if x.strip()]
        # 负责人同时出现在参与人里会造成两套名单和统计口径；保存时去重，不阻断操作。
        participants_list = [x for x in participants_list if x not in owner_list]
        owner = ','.join(owner_list)
        participants = ','.join(participants_list)
        pname = (request.form.get('name','') or '').strip()
        # v17.9.42.0：名称必填必须由后端兜底，否则直接 POST 能造出空名项目（列表无法检索、导出无标题）。
        if not pname:
            flash('项目名称不能为空', 'error')
            return redirect(url_for('wbs.wbs_projects'))
        group_tag = _wbs_group_tag(pname, request.form.get('group_tag',''))
        db.execute('''INSERT INTO wbs_projects (name, description, owner, participants, start_date, end_date, status, approver, approval_status, version_no, version_product, group_tag, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (pname, request.form.get('description',''), owner, participants,
             request.form.get('start_date',''), request.form.get('end_date',''),
             request.form.get('status','进行中'), approver, approval_status, '', '', group_tag, now, now))
        pid = db.execute('SELECT last_insert_rowid()').fetchone()[0]
        db.commit()
        log_operation('WBS', '新建项目', request.form.get('name',''), session.get('username','admin'), project_id=pid)
        if is_admin:
            return redirect(url_for('wbs.wbs_project_detail', pid=pid))
        else:
            flash('项目已提交，等待管理员审批通过后才能导入任务。', 'success')
            return redirect(url_for('wbs.wbs_projects'))
    return render_template('wbs_project_form.html', p=None, admins=admins, users=users,
                           can_change_owner=True, can_change_participants=True,
                           owner_sel=[], part_sel=[])


@blueprint.route('/wbs/<int:pid>/edit', methods=['GET', 'POST'])
def wbs_project_edit(pid):
    db = get_db()
    p = db.execute('SELECT * FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not p:
        return redirect(url_for('wbs.wbs_projects'))
    is_admin = session.get('user_role') in ('admin', 'platform_admin')
    if not _wbs_is_project_owner(db, pid):
        flash('仅项目负责人或管理员可编辑项目', 'error')
        return redirect(url_for('wbs.wbs_projects'))
    users = _all_active_users(db)
    if request.method == 'POST':
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        # v13.0.0.35：项目名必填、日期必须真实且结束不早于开始，避免脏数据破坏预警与统计
        name = (request.form.get('name') or '').strip()
        if not name:
            flash('项目名称不能为空', 'error')
            return redirect(url_for('wbs.wbs_project_edit', pid=pid))
        start_date = (request.form.get('start_date') or '').strip()
        end_date = (request.form.get('end_date') or '').strip()
        for f, v in (('开始日期', start_date), ('结束日期', end_date)):
            if v:
                try:
                    datetime.strptime(v, '%Y-%m-%d')
                except ValueError:
                    flash(f'{f}格式无效，应为 YYYY-MM-DD', 'error')
                    return redirect(url_for('wbs.wbs_project_edit', pid=pid))
        if start_date and end_date and end_date < start_date:
            flash('结束日期不能早于开始日期', 'error')
            return redirect(url_for('wbs.wbs_project_edit', pid=pid))
        if is_admin:
            owner_list = [x.strip() for x in request.form.getlist('owner') if x.strip()]
            owner = ','.join(owner_list) or (p['owner'] or '')
        else:
            # v17.9.2.0：项目负责人可维护参与人，但不能改 owner，避免自己给自己扩权
            owner = p['owner'] or ''
            owner_list = [x.strip() for x in owner.replace('，', ',').split(',') if x.strip()]
        participants_list = [x.strip() for x in request.form.getlist('participants') if x.strip()]
        participants_list = [x for x in participants_list if x not in owner_list]
        participants = ','.join(participants_list) or ('' if is_admin else (p['participants'] or ''))
        group_tag = _wbs_group_tag(name, request.form.get('group_tag',''))
        db.execute('''UPDATE wbs_projects SET name=?, description=?, owner=?, participants=?,
            start_date=?, end_date=?, group_tag=?, updated_at=? WHERE id=?''',
            (name, request.form.get('description',p['description']),
             owner, participants, start_date, end_date, group_tag, now, pid))
        db.commit()
        log_operation('WBS', '编辑项目',
                      f'项目#{pid}「{name}」更新；负责人={owner or "未设置"}；参与人={participants or "未设置"}',
                      session.get('username', ''), project_id=pid)
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    owner_sel = [n.strip() for n in (p['owner'] or '').replace('，', ',').split(',') if n.strip()]
    part_sel = [n.strip() for n in (p['participants'] or '').replace('，', ',').split(',') if n.strip()]
    return render_template('wbs_project_form.html', p=p, admins=[],
                           users=users,
                           owner_sel=owner_sel, part_sel=part_sel,
                           can_change_owner=is_admin,
                           can_change_participants=is_admin or _wbs_is_project_owner(db, pid))


@blueprint.route('/wbs/<int:pid>/approve', methods=['POST'])
def wbs_project_approve(pid):
    if session.get('user_role') not in ('admin', 'platform_admin'):
        flash('只有管理员可以审批项目。', 'error')
        return redirect(url_for('wbs.wbs_projects'))
    db = get_db()
    action = (request.form.get('action') or '').strip()
    if action not in ('approve', 'reject'):
        flash('审批动作无效：必须明确选择「通过」或「驳回」，本次未修改项目状态。', 'error')
        return redirect(url_for('wbs.wbs_projects'))
    status = '已通过' if action == 'approve' else '已驳回'
    db.execute('UPDATE wbs_projects SET approval_status=?, updated_at=datetime("now","localtime") WHERE id=?', (status, pid))
    db.commit()
    log_operation('WBS', '项目审批', f'项目#{pid} → {status}', session.get('username','admin'), project_id=pid)
    flash(f'项目审批结果：{status}。', 'success')
    return redirect(url_for('wbs.wbs_projects'))


@blueprint.route('/wbs/<int:pid>/resubmit', methods=['POST'])
def wbs_project_resubmit(pid):
    """普通用户：项目被驳回后重新提交审批"""
    if session.get('user_role') in ('admin', 'platform_admin'):
        return jsonify({'ok': False, 'msg': '管理员无需重新提交'}), 400
    db = get_db()
    p = db.execute('SELECT * FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not p:
        return jsonify({'ok': False, 'msg': '项目不存在'}), 404
    if not _wbs_is_project_owner(db, pid):
        return jsonify({'ok': False, 'msg': '只有项目负责人可以重新提交'}), 403
    if p['approval_status'] != '已驳回':
        return jsonify({'ok': False, 'msg': '只有被驳回的项目可以重新提交'}), 400
    db.execute('''UPDATE wbs_projects SET approval_status='待审批', updated_at=datetime("now","localtime") WHERE id=?''', (pid,))
    db.commit()
    log_operation('WBS', '重新提交', f'项目#{pid} 重新提交审批', session.get('username','admin'), project_id=pid)
    return jsonify({'ok': True})


@blueprint.route('/wbs/recycle')
def wbs_recycle():
    """回收站：仅管理员/平台管理员可见；访问时惰性清理过期项"""
    if not _wbs_is_admin():
        flash('无权限访问回收站', 'error')
        return redirect(url_for('wbs.wbs_projects'))
    db = get_db()
    _init_recycle_tables()
    cleared = _recycle_cleanup()
    items = db.execute('SELECT * FROM wbs_recycle ORDER BY id DESC').fetchall()
    return render_template('wbs_recycle.html', items=items, cleared=cleared)


@blueprint.route('/wbs/recycle/<int:rid>/restore', methods=['POST'])
def wbs_recycle_restore(rid):
    """从回收站恢复（复用原 id；附件文件一并放回）"""
    if not _wbs_is_admin():
        flash('无权限', 'error')
        return redirect(url_for('wbs.wbs_projects'))
    db = get_db()
    _init_recycle_tables()
    r = db.execute('SELECT * FROM wbs_recycle WHERE id=?', (rid,)).fetchone()
    if not r:
        flash('回收站记录不存在或已过期清理', 'error')
        return redirect(url_for('wbs.wbs_recycle'))
    try:
        snap = json.loads(r['snapshot'])
        if r['obj_type'] == 'project':
            _insert_dup_rows(db, 'wbs_projects', [snap['project']])
            _insert_dup_rows(db, 'wbs_tasks', snap['tasks'])
        elif r['obj_type'] == 'task':
            t = snap['task']
            if not db.execute('SELECT id FROM wbs_projects WHERE id=?', (t['project_id'],)).fetchone():
                raise RuntimeError('原项目已被删除，请先恢复该项目，再恢复此任务')
            _insert_dup_rows(db, 'wbs_tasks', [t] + snap.get('children', []))
        db.commit()
        n = _restore_attachments(rid)
        db.execute('DELETE FROM wbs_recycle WHERE id=?', (rid,))
        db.commit()
        log_operation('WBS', '恢复', f'从回收站恢复{("项目" if r["obj_type"]=="project" else "任务")}「{r["name"]}」(附件{n}个)',
                      session.get('username', ''),
                      project_id=(r['obj_id'] if r['obj_type'] == 'project' else None))
        flash(f'已恢复「{r["name"]}」（附件{n}个一并还原）', 'success')
    except Exception as e:
        db.rollback()
        flash(f'恢复失败：{e}', 'error')
    return redirect(url_for('wbs.wbs_recycle'))


@blueprint.route('/wbs/recycle/<int:rid>/purge', methods=['POST'])
def wbs_recycle_purge(rid):
    """彻底删除回收站记录（含附件文件，不可恢复）"""
    if not _wbs_is_admin():
        flash('无权限', 'error')
        return redirect(url_for('wbs.wbs_projects'))
    db = get_db()
    _init_recycle_tables()
    r = db.execute('SELECT * FROM wbs_recycle WHERE id=?', (rid,)).fetchone()
    if not r:
        flash('回收站记录不存在', 'error')
    else:
        _rm_recycle_files(rid)
        db.execute('DELETE FROM wbs_recycle WHERE id=?', (rid,))
        db.commit()
        log_operation('WBS', '彻底删除', f'从回收站彻底删除「{r["name"]}」(rid={rid})', session.get('username', ''))
        flash(f'「{r["name"]}」已彻底删除，不可恢复', 'success')
    return redirect(url_for('wbs.wbs_recycle'))


@blueprint.route('/wbs/<int:pid>/delete', methods=['POST'])
def wbs_project_delete(pid):
    """管理员删除项目（级联删除其下所有任务）"""
    if session.get('user_role') not in ('admin', 'platform_admin'):
        flash('只有管理员可以删除项目', 'error')
        return redirect(url_for('wbs.wbs_projects'))
    db = get_db()
    p = db.execute('SELECT * FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not p:
        flash('项目不存在', 'error')
        return redirect(url_for('wbs.wbs_projects'))
    _init_recycle_tables()
    tasks = db.execute('SELECT * FROM wbs_tasks WHERE project_id=? ORDER BY id', (pid,)).fetchall()
    rid = _insert_recycle(db, 'project', pid, p['name'],
                          {'project': dict(p), 'tasks': [dict(t) for t in tasks]},
                          session.get('username', ''))
    moved = _move_attachments_to_recycle(db, [t['id'] for t in tasks], rid)
    db.execute('DELETE FROM wbs_tasks WHERE project_id=?', (pid,))
    db.execute('DELETE FROM wbs_projects WHERE id=?', (pid,))
    db.commit()
    log_operation('WBS', '删除项目', f'项目#{pid}「{p["name"]}」移入回收站(rid={rid}, 附件{moved}个)',
                  session.get('username', ''), project_id=pid)
    flash(f'项目「{p["name"]}」已移入回收站（保留7天，可恢复）', 'success')
    return redirect(url_for('wbs.wbs_projects'))


@blueprint.route('/wbs/<int:pid>')
def wbs_project_detail(pid):
    db = get_db()
    p = db.execute('SELECT * FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not p:
        return redirect(url_for('wbs.wbs_projects'))
    p = dict(p)
    p['owner_disp'] = _resolve_display(p.get('owner'))
    p['participants_disp'] = _resolve_display(p.get('participants'))
    # v16.0.8.2：进详情页先把「编号 → 父任务」对账一次。
    # 历史数据里改过编号但 parent_id 仍指向旧父任务，会形成看不见的父子关系；
    # 编号才是 WBS 层级的唯一依据，这里按编号重新挂接，找不到父编号就落到根级。
    _link_fixed = _reconcile_task_links(db, pid)
    if _link_fixed:
        db.commit()
        log_operation('WBS', '父任务关系校正',
                      f'P{pid} 按 WBS 编号校正 {_link_fixed} 条任务的父任务关系',
                      session.get('username', ''), project_id=pid)
    # v13.0.0.29：进详情页先把父任务的「状态/进度」按子任务对账一次，自愈历史不一致数据
    _reconcile_project_rollups(db, pid)
    # v17.8.19.0：编号跳号只提示、不自动改；由用户点「整理编号」显式重排
    code_gaps = _wbs_code_gaps(db, pid)
    tasks = db.execute('SELECT * FROM wbs_tasks WHERE project_id=?', (pid,)).fetchall()
    # 自然排序：按 WBS 编号的数字分段排序（1.10 排在 1.2 之后），同编号按 id 稳定
    tasks = sorted(tasks, key=lambda t: (_natural_key(t['wbs_code'] or ''), t['id']))
    # v13.0.0.13：任务负责人显示名（v13 起 owner 存 username，展示统一转人名）
    tasks = [_with_owner_disp(t) for t in tasks]
    dmap = demand_version_map([(t.get('demand_no') or '') for t in tasks])
    task_map = {t['id']: t for t in tasks}
    for x in tasks:
        eff_no, eff_product = _effective_task_version(x, dmap, task_map)
        x['version_no_display'] = eff_no
        x['version_product_display'] = eff_product
        x['version_inherited'] = ((x.get('version_mode') or 'demand') == 'demand'
                                  and bool(eff_no))
    # v13.0.0.30：标出「有子任务的行」，这类行的进度由子任务自动汇总，页面不再给可拖的进度条
    _pids = set(x['parent_id'] for x in tasks if x['parent_id'])
    _codes = {(x['wbs_code'] or '').strip() for x in tasks}
    project_owner = _wbs_is_project_owner(db, pid)
    project_approved, _ = _wbs_project_approved(db, pid)
    for x in tasks:
        x['has_kids'] = x['id'] in _pids
        code = (x['wbs_code'] or '').strip()
        pcode = _wbs_parent_code(code)
        x['depth'] = code.count('.') if code else 0
        # v17.8.25.0：编号带点号却没有父任务的孤儿行，页面上单独打标，避免误读成别人的子任务
        x['orphan'] = bool(pcode) and pcode not in _codes
        perms = _wbs_task_perms(db, x, project_approved=project_approved, project_owner=project_owner)
        x['can_struct'] = perms['struct']
        x['can_exec'] = perms['exec']
        x['can_content'] = perms['content']
        x['can_note'] = perms['note']
        x['can_attach'] = perms['attach']
        x['can_del_attach'] = perms['del_attach']
        x['can_download'] = perms['download']
        x['can_delete'] = perms['delete']
        x['is_task_owner'] = perms['is_task_owner']
        x['is_collaborator'] = perms['is_collaborator']
    # v17.9.37.0：详情页关键词搜索在服务端算，命中的任务连同它的上级一起保留，
    # 否则按关键词筛完只剩孤儿子任务，层级看不懂。命中数按「真正匹配的任务条数」报。
    kw = (request.args.get('kw') or '').strip()
    tasks_total = len(tasks)
    matched_count = tasks_total
    if kw:
        needle = kw.lower()

        def _hit(t):
            hay = ' '.join([(t.get('wbs_code') or ''), (t.get('name') or ''), (t.get('content') or ''),
                            (t.get('owner') or ''), (t.get('owner_disp') or ''),
                            (t.get('demand_no') or ''), (t.get('note') or ''), (t.get('status') or '')])
            return needle in hay.lower()
        hits = [t for t in tasks if _hit(t)]
        matched_count = len(hits)
        keep = {t['id'] for t in hits}
        for t in hits:
            cur = t
            guard = 0
            while cur and cur.get('parent_id') and guard < 20:
                keep.add(cur['parent_id'])
                cur = task_map.get(cur['parent_id'])
                guard += 1
        tasks = [t for t in tasks if t['id'] in keep]
    # 分组：父任务（阶段）和子任务
    phases = [t for t in tasks if t['parent_id'] == 0]
    pending_count = db.execute("SELECT COUNT(*) FROM wbs_tasks WHERE project_id=? AND approval_status='待审批'", (pid,)).fetchone()[0]
    rejected_count = db.execute("SELECT COUNT(*) FROM wbs_tasks WHERE project_id=? AND approval_status='已驳回'", (pid,)).fetchone()[0]
    # v17.10.0.3：本项目里当前挂着「完成待审」的任务数（页面顶部给审批人一个入口）
    try:
        pending_done = db.execute(
            "SELECT COUNT(*) FROM wbs_tasks WHERE project_id=? AND COALESCE(done_req,'')='待审批'",
            (pid,)).fetchone()[0]
    except Exception:
        pending_done = 0
    # v17.9.2.0：项目负责人是项目管理者；参与人员不再拥有全项目编辑权
    can_edit_project = project_owner
    can_quickadd = project_owner
    can_delete_tasks = project_owner
    # 系统附件总占用（uploads/wbs 目录）
    attach_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads', 'wbs')
    attach_bytes = 0
    attach_count = 0
    if os.path.isdir(attach_dir):
        for fn in os.listdir(attach_dir):
            fp = os.path.join(attach_dir, fn)
            if os.path.isfile(fp):
                try:
                    attach_bytes += os.path.getsize(fp)
                    attach_count += 1
                except OSError:
                    pass
    attach_mb = round(attach_bytes / 1024 / 1024, 1)
    # v17.9.27：项目操作记录直接取 operation_logs 中带 project_id 的 WBS 记录。
    project_logs = _project_logs(db, pid, 100)
    log_total = _project_log_count(db, pid)
    # v13.0.0.13：负责人下拉候选（在册全部用户）
    # 注意必须转成普通 dict 再传模板：sqlite3.Row 无法被 tojson 序列化，
    # 渲染出的字符串带 HTML 实体（&#34;），会让整个 <script> 语法错误、页面所有按钮失效。
    try:
        pick_rows = db.execute(
            "SELECT username, display_name FROM users WHERE COALESCE(deleted,0)=0 "
            "ORDER BY COALESCE(NULLIF(display_name,''), username)"
        ).fetchall()
        pick_users = [{'username': (r['username'] or ''),
                       'display_name': (r['display_name'] or '')} for r in pick_rows]
    except Exception:
        # 老库结构差异（如缺 deleted 列）时不让整页挂掉：下拉退化为纯手输
        pick_users = []
    # 直接生成已做 HTML 转义的 JSON 文本：Flask 的 tojson 返回普通字符串，
    # 会被 autoescape 二次转义成 &#34;，在 <script> 里不解码 → 整段脚本语法错误。
    pick_users_json = (json.dumps(pick_users, ensure_ascii=False)
                       .replace('<', '\\u003c').replace('>', '\\u003e')
                       .replace('&', '\\u0026').replace("'", '\\u0027'))
    # v13.0.0.21：项目名要进 JS 常量，按 pick_users_json 同样的方式预转义，避免 autoescape 变成 &#34;
    project_name_json = (json.dumps(p['name'] or '', ensure_ascii=False)
                         .replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026'))
    return render_template('wbs_project_detail.html', p=p, tasks=tasks, phases=phases,
                           project_name_json=project_name_json,
                           pending_count=pending_count, rejected_count=rejected_count,
                           pending_done=pending_done,
                           can_edit_project=can_edit_project, can_quickadd=can_quickadd,
                           can_import=can_quickadd, can_delete_tasks=can_delete_tasks,
                           can_resubmit_project=project_owner,
                           can_resubmit_tasks=project_owner,
                           attach_mb=attach_mb, attach_count=attach_count,
                           pick_users=pick_users, pick_users_json=pick_users_json,
                           code_gaps=code_gaps,
                           code_gap_count=sum(g['count'] for g in code_gaps),
                           project_logs=project_logs,
                           log_count=log_total, kw=kw, tasks_total=tasks_total,
                           matched_count=matched_count,
                           versions=_version_options())


def wbs_version_project_options(product='', version_no=''):
    """版本详情“展开到 WBS”弹层用的项目候选（按版本匹配优先）。"""
    db = get_db()
    rows = db.execute(
        'SELECT id, name, owner, participants, start_date, end_date, status, approval_status, '
        'COALESCE(version_no,\'\') version_no, COALESCE(version_product,\'\') version_product '
        'FROM wbs_projects ORDER BY id DESC'
    ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item['owner_disp'] = _resolve_display(item.get('owner') or '')
        item['same_version'] = bool(version_no and (item.get('version_no') or '') == version_no
                                    and (not product or (item.get('version_product') or '') == product))
        item['can_use'] = _wbs_is_project_owner(db, item['id'])
        out.append(item)
    out.sort(key=lambda x: (0 if x['same_version'] else 1, -(x['id'] or 0)))
    return out


def wbs_find_project_for_version(product, version_no):
    """按产品+版本查已有 WBS 项目，优先返回同版本项目。"""
    db = get_db()
    row = db.execute(
        "SELECT id FROM wbs_projects WHERE COALESCE(version_no,'')=? "
        "AND COALESCE(version_product,'')=? ORDER BY id LIMIT 1",
        (version_no or '', product or '')
    ).fetchone()
    return row['id'] if row else 0


def wbs_create_project_for_version(product, version_no, name='', start_date='', end_date=''):
    """产品负责人从版本详情一键建 WBS 项目，返回 (项目ID, 是否新建)。

    同一产品+版本已有项目时直接复用，避免快速重复点击或并发提交生成多个同名项目。
    """
    owner = (session.get('username') or '').strip()
    pname = (name or '').strip() or ('%s %s 版本交付' % (product or '未指定产品', version_no or '未指定版本'))
    with _VERSION_PROJECT_LOCK:
        db = get_db()
        existing = wbs_find_project_for_version(product, version_no)
        if existing:
            return existing, False
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        group_tag = _wbs_group_tag(pname, '')
        db.execute('''INSERT INTO wbs_projects
            (name, description, owner, participants, start_date, end_date, status, approver, approval_status,
             product_code, version_no, version_product, group_tag, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (pname, '由版本 %s / %s 一键创建，用于展开本版需求并承接交付任务。' % (product or '-', version_no or '-'),
             owner, '', start_date or '', end_date or '', '进行中', 'system:version_expand', '已通过',
             product or '', version_no or '', product or '', group_tag, now, now))
        pid = db.execute('SELECT last_insert_rowid()').fetchone()[0]
        db.commit()
    log_operation('WBS', '版本一键建项目', 'P%s %s / %s' % (pid, product or '-', version_no or '-'), owner, project_id=pid)
    return pid, True


def wbs_expand_version_tasks(pid, product, version_no):
    """把版本需求展开成 WBS 需求交付父任务；供 WBS 页和版本详情共用。

    返回 {'created': [...], 'skipped': [...], 'error': ''}，不 flash，由路由层决定提示和跳转。
    """
    with _VERSION_PROJECT_LOCK:
        return _wbs_expand_version_tasks_impl(pid, product, version_no)


def _wbs_expand_version_tasks_impl(pid, product, version_no):
    db = get_db()
    p = db.execute('SELECT * FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not p:
        return {'created': [], 'skipped': [], 'error': 'WBS 项目不存在'}
    if not _wbs_is_project_owner(db, pid):
        owner = _resolve_display(p['owner'] or '') or '项目负责人'
        return {'created': [], 'skipped': [],
                'error': '你不是项目「%s」的负责人，不能导入需求；请联系项目负责人 %s，或让管理员把你加为负责人'
                         % (p['name'] or ('P%s' % pid), owner)}
    okp, msgp = _wbs_project_approved(db, pid)
    if not okp:
        return {'created': [], 'skipped': [], 'error': msgp}
    demands = demands_of_version(version_no, product)
    if not demands:
        return {'created': [], 'skipped': [], 'error': '版本 %s / %s 下没有可导入的需求（已关闭/不做的不导入）'
                                                        % (product or '-', version_no or '-')}
    existing = {(r['demand_no'] or '').strip() for r in
                db.execute("SELECT demand_no FROM wbs_tasks WHERE project_id=? AND COALESCE(demand_no,'')<>''",
                           (pid,)).fetchall()}
    used = {(r['wbs_code'] or '').strip() for r in
            db.execute('SELECT wbs_code FROM wbs_tasks WHERE project_id=?', (pid,)).fetchall()}
    next_num = 1
    approval = '已通过' if (_wbs_is_admin() or
                            (p['approval_status'] == '已通过' and (p['approver'] or '') == 'system:version_expand'
                             and _wbs_is_project_owner(db, pid))) else '待审批'
    created, skipped = [], []
    try:
        for d in demands:
            demand_no = (d.get('no') or '').strip()
            if not demand_no or demand_no in existing:
                skipped.append(demand_no or (d.get('title') or ''))
                continue
            while str(next_num) in used:
                next_num += 1
            code = str(next_num)
            next_num += 1
            used.add(code)
            content = (d.get('description') or '').strip()
            acceptance = (d.get('acceptance') or '').strip()
            if acceptance:
                content = (content + '\n\n验收口径：' + acceptance).strip()
            db.execute('''INSERT INTO wbs_tasks
                (project_id, wbs_code, parent_id, name, work_content, owner, collaborators,
                 plan_start, plan_end, deliverable, priority, status, progress, approval_status,
                 version_no, version_product, version_mode, task_type, demand_no, dates_auto)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)''',
                (pid, code, 0, '需求交付 · %s' % (d.get('title') or demand_no), content,
                 _to_username(d.get('dev_owner') or d.get('scheme_owner') or d.get('owner') or ''), '',
                 (p['start_date'] or ''), (d.get('expected_date') or p['end_date'] or ''),
                 '需求交付：%s' % demand_no, 'P2中', '未开始', 0, approval,
                 version_no or '', product or '', 'demand', '需求交付', demand_no))
            existing.add(demand_no)
            created.append('%s %s' % (demand_no, d.get('title') or ''))
        db.commit()
    except Exception as exc:
        db.rollback()
        return {'created': [], 'skipped': [], 'error': '导入失败，已回滚：%s' % exc}
    log_operation('WBS', '版本需求展开',
                  'P%s 导入 %s/%s：新增 %s，跳过 %s' % (pid, product or '-', version_no,
                                                       len(created), len(skipped)),
                  session.get('username', ''), project_id=pid)
    return {'created': created, 'skipped': skipped, 'error': ''}


@blueprint.route('/wbs/<int:pid>/import-version', methods=['GET', 'POST'])
def wbs_import_version(pid):
    """把版本规划里的需求批量展开成 WBS 需求交付父任务（v17.8.7）。

    只展开到“一条需求一个父任务”，子任务由负责人在父任务下继续拆；
    系统不替业务编造任务粒度、责任人和计划日期。
    """
    db = get_db()
    p = db.execute('SELECT * FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not p:
        return redirect(url_for('wbs.wbs_projects'))
    if not _wbs_is_project_owner(db, pid):
        flash('只有项目负责人或管理员可以从版本导入需求', 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    okp, msgp = _wbs_project_approved(db, pid)
    if not okp:
        flash(msgp, 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))

    counts = {}
    try:
        con = get_plugin_db('demand_order')
        for r in con.execute(
                "SELECT version_no, COALESCE(version_product,'') AS product_code, COUNT(*) AS n "
                "FROM demand_order_orders WHERE COALESCE(version_no,'')<>'' "
                "AND COALESCE(status,'')<>'已关闭' "
                "AND COALESCE(review_result,'') NOT IN ('不做','不通过','驳回','已拒绝') "
                "GROUP BY version_no, version_product"):
            counts[(r['product_code'], r['version_no'])] = r['n']
    except Exception:
        counts = {}
    options = _version_options()
    for v in options:
        v['demand_count'] = counts.get((v['product_code'], v['version_no']), 0)
    products = sorted({(v['product_code'] or '') for v in options})
    existing = {(r['demand_no'] or '').strip() for r in
                db.execute("SELECT demand_no FROM wbs_tasks WHERE project_id=? AND COALESCE(demand_no,'')<>''",
                           (pid,)).fetchall()}
    # v17.9.6.1：恢复“产品 + 产品对应版本”两个选择框；同时兼容旧的 version=产品|版本 链接。
    raw_version = (request.args.get('version') or '').strip()
    selected_product = (request.args.get('product') or '').strip()
    selected_version = raw_version
    if '|' in selected_version:
        packed_product, packed_version = [x.strip() for x in selected_version.split('|', 1)]
        selected_product = selected_product or packed_product
        selected_version = packed_version
    if selected_version and not selected_product:
        matched = [v for v in options if v['version_no'] == selected_version]
        if len(matched) == 1:
            selected_product = matched[0]['product_code'] or ''
    if selected_product and selected_product not in products:
        products.append(selected_product)
    preview = demands_of_version(selected_version, selected_product) if selected_version else []
    for d in preview:
        d['already'] = (d.get('no') or '') in existing

    if request.method == 'POST':
        ref = (request.form.get('version_ref') or '').strip()
        product, ver = '', ref
        if '|' in ref:
            product, ver = [x.strip() for x in ref.split('|', 1)]
        result = wbs_expand_version_tasks(pid, product, ver)
        if result['error']:
            flash(result['error'], 'error')
            return redirect(url_for('wbs.wbs_import_version', pid=pid, version=ref))
        flash('已从版本 %s 导入 %d 条需求父任务%s。请在父任务下继续拆子任务。'
              % (ver, len(result['created']),
                 ('，跳过已存在的 %d 条' % len(result['skipped'])) if result['skipped'] else ''),
              'success')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))

    return render_template('wbs_import_version.html', active='wbs', p=p,
                           versions=options, products=products,
                           selected_product=selected_product,
                           selected_version=selected_version, preview=preview,
                           existing_count=len(existing))


# ============ v17.9.26 直接导入需求（不要求需求已排版本） ============

_DIRECT_IMPORT_STATUSES = ('方案已定', '交付中')


def _direct_demand_rows(product='', q='', ids=None):
    """可提前开工的需求：已定方案、还没有版本号。

    这里只做候选与校验，不替业务改版本、不改需求状态。
    任务仍然按“跟随来源需求”建，等这条需求以后被纳入版本，
    WBS 的生效版本会自动跟着变，不需要重新挂一次。
    """
    try:
        con = get_plugin_db('demand_order')
    except Exception:
        return []
    sql = ("SELECT id, no, title, status, priority, product_code, dev_owner, scheme_owner, owner, "
           "expected_date, description, acceptance, COALESCE(version_no,'') AS version_no "
           "FROM demand_order_orders "
           "WHERE COALESCE(version_no,'')='' "
           "AND status IN (%s) "
           "AND COALESCE(review_result,'') NOT IN ('不做','不通过','驳回','已拒绝')"
           % ','.join("'%s'" % x for x in _DIRECT_IMPORT_STATUSES))
    params = []
    if (product or '').strip():
        sql += " AND COALESCE(product_code,'')=?"
        params.append(product.strip())
    if (q or '').strip():
        # v17.9.37.0：转义通配符，搜索词里的 % / _ 按字面匹配
        _qc, _qa = listkit.like_any(q, ["COALESCE(no,'')", "COALESCE(title,'')"])
        sql += " AND " + _qc
        params.extend(_qa)
    ids = [int(x) for x in (ids or []) if str(x).strip().isdigit()]
    if ids:
        sql += " AND id IN (%s)" % ','.join('?' * len(ids))
        params.extend(ids)
    sql += (" ORDER BY CASE priority WHEN '紧急' THEN 1 WHEN '高' THEN 2 "
            "WHEN '中' THEN 3 ELSE 4 END, id DESC")
    try:
        return [dict(r) for r in con.execute(sql, tuple(params)).fetchall()]
    except Exception:
        return []


def _direct_demand_products():
    try:
        con = get_plugin_db('demand_order')
        rows = con.execute(
            "SELECT DISTINCT COALESCE(product_code,'') AS product_code "
            "FROM demand_order_orders WHERE COALESCE(version_no,'')='' "
            "AND status IN ('方案已定','交付中') "
            "AND COALESCE(review_result,'') NOT IN ('不做','不通过','驳回','已拒绝') "
            "ORDER BY product_code").fetchall()
        return [r['product_code'] for r in rows if (r['product_code'] or '').strip()]
    except Exception:
        return []


def wbs_import_demands_direct(pid, demand_ids):
    """把未排版本的需求直接展开成 WBS 父任务。

    与“从版本导入”的差别只有入口：任务仍写 version_mode='demand'，
    版本号留空。需求以后被版本规划纳入时，任务生效版本自动跟随。
    """
    db = get_db()
    p = db.execute('SELECT * FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not p:
        return {'created': [], 'skipped': [], 'error': 'WBS 项目不存在'}
    if not _wbs_is_project_owner(db, pid):
        return {'created': [], 'skipped': [], 'error': '只有项目负责人或管理员可以导入需求'}
    okp, msgp = _wbs_project_approved(db, pid)
    if not okp:
        return {'created': [], 'skipped': [], 'error': msgp}
    demands = _direct_demand_rows(ids=demand_ids)
    if not demands:
        return {'created': [], 'skipped': [],
                'error': '没有可导入的需求：只支持“方案已定/交付中”且尚未排版本的需求'}
    existing = {(r['demand_no'] or '').strip() for r in
                db.execute("SELECT demand_no FROM wbs_tasks WHERE project_id=? AND COALESCE(demand_no,'')<>''",
                           (pid,)).fetchall()}
    used = {(r['wbs_code'] or '').strip() for r in
            db.execute('SELECT wbs_code FROM wbs_tasks WHERE project_id=?', (pid,)).fetchall()}
    next_num = 1
    # 项目负责人直接导入即生效；项目页复用 operation_logs 的项目归属，不另记一份。
    approval = '已通过'
    batch_id = 'DI%s%03d' % (datetime.now().strftime('%Y%m%d%H%M%S'), random.randint(0, 999))
    created, skipped = [], []
    try:
        for d in demands:
            demand_no = (d.get('no') or '').strip()
            if not demand_no or demand_no in existing:
                skipped.append(demand_no or (d.get('title') or ''))
                continue
            while str(next_num) in used:
                next_num += 1
            code = str(next_num)
            next_num += 1
            used.add(code)
            content = (d.get('description') or '').strip()
            acceptance = (d.get('acceptance') or '').strip()
            if acceptance:
                content = (content + '\n\n验收口径：' + acceptance).strip()
            task_name = '需求交付 · %s' % (d.get('title') or demand_no)
            db.execute('''INSERT INTO wbs_tasks
                (project_id, wbs_code, parent_id, name, work_content, owner, collaborators,
                 plan_start, plan_end, deliverable, priority, status, progress, approval_status,
                 version_no, version_product, version_mode, task_type, demand_no, dates_auto)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)''',
                (pid, code, 0, task_name, content,
                 _to_username(d.get('dev_owner') or d.get('scheme_owner') or d.get('owner') or ''), '',
                 (p['start_date'] or ''), (d.get('expected_date') or p['end_date'] or ''),
                 '需求交付：%s' % demand_no, 'P2中', '未开始', 0, approval,
                 '', '', 'demand', '需求交付', demand_no))
            existing.add(demand_no)
            created.append('%s %s' % (demand_no, d.get('title') or ''))
        if not created:
            # 全部是已导入过的需求：不动库，也不写一条“新增 0”的假记录。
            return {'created': [], 'skipped': skipped, 'error': '', 'noop': True}
        # 免审批动作必须和业务写入同事务：记录失败就不让任务生效。
        actor_label = '管理员' if _wbs_is_admin() else '项目负责人'
        log_operation('WBS', '直接导入需求',
                      'P%s %s直接导入（免审批）：新增 %s，跳过 %s，批次 %s；%s'
                      % (pid, actor_label, len(created), len(skipped), batch_id,
                         '；'.join(created[:8]) + (' 等' if len(created) > 8 else '')),
                      session.get('username', ''), project_id=pid, db=db, strict=True)
        db.commit()
    except Exception as exc:
        db.rollback()
        return {'created': [], 'skipped': [], 'error': '导入失败，已回滚：%s' % exc}
    return {'created': created, 'skipped': skipped, 'error': ''}


@blueprint.route('/wbs/<int:pid>/import-demand', methods=['GET', 'POST'])
def wbs_import_demand(pid):
    """从“未排版本”的需求池直接挑需求提前开工（v17.9.26）。"""
    db = get_db()
    p = db.execute('SELECT * FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not p:
        return redirect(url_for('wbs.wbs_projects'))
    if not _wbs_is_project_owner(db, pid):
        flash('只有项目负责人或管理员可以直接导入需求', 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    okp, msgp = _wbs_project_approved(db, pid)
    if not okp:
        flash(msgp, 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))

    if request.method == 'POST':
        ids = request.form.getlist('demand_ids')
        if not ids:
            flash('请至少勾选一条需求', 'error')
            return redirect(url_for('wbs.wbs_import_demand', pid=pid))
        result = wbs_import_demands_direct(pid, ids)
        if result['error']:
            flash(result['error'], 'error')
        elif result.get('noop'):
            flash('没有新增：勾选的 %d 条需求已经在本项目里，已跳过。' % len(result['skipped']), 'warning')
        else:
            flash('已直接导入 %d 条需求父任务%s。需求以后纳入版本时，任务会自动跟随版本；本次导入已记入本项目操作记录。'
                  % (len(result['created']),
                     ('，跳过已存在的 %d 条' % len(result['skipped'])) if result['skipped'] else ''),
                  'success')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))

    products = _direct_demand_products()
    product_arg = request.args.get('product')
    selected_product = ((p['product_code'] or '') if product_arg is None else product_arg).strip()
    q = (request.args.get('q') or '').strip()
    candidates = _direct_demand_rows(selected_product, q)
    existing = {(r['demand_no'] or '').strip() for r in
                db.execute("SELECT demand_no FROM wbs_tasks WHERE project_id=? AND COALESCE(demand_no,'')<>''",
                           (pid,)).fetchall()}
    for d in candidates:
        d['already'] = (d.get('no') or '') in existing
    already_count = sum(1 for d in candidates if d.get('already'))
    importable_count = len(candidates) - already_count
    return render_template('wbs_import_demand.html', active='wbs', p=p,
                           products=products, selected_product=selected_product,
                           q=q, candidates=candidates,
                           existing_count=len(existing),
                           already_count=already_count,
                           importable_count=importable_count)


def _effective_task_version(task, demand_versions=None, task_map=None):
    """任务最终生效版本（v17.8.7 任务级口径，v17.8.21 补齐父子继承）。

    demand          跟随来源需求（有 demand_no 时取需求工单当前版本）
    explicit/version 任务单独指定版本（兼容历史 version_mode='version'）
    none            明确不挂版本（管理/支持类任务）
    子任务没填版本时，沿父任务向上继承，避免版本交付页漏任务。
    """
    seen = set()
    cur = task
    while cur and cur.get('id') not in seen:
        seen.add(cur.get('id'))
        mode = (cur.get('version_mode') or 'demand').strip()
        if mode == 'none':
            return '', ''
        if mode in ('explicit', 'version') and (cur.get('version_no') or '').strip():
            return (cur.get('version_no') or '').strip(), (cur.get('version_product') or '').strip()
        demand_no = (cur.get('demand_no') or '').strip()
        if demand_no and demand_versions:
            d = demand_versions.get(demand_no) or {}
            if (d.get('version_no') or '').strip():
                return (d.get('version_no') or '').strip(), (d.get('version_product') or '').strip()
        cur = task_map.get(cur.get('parent_id')) if (task_map and cur.get('parent_id')) else None
    return '', ''


def _check_version_ref(no, product):
    """新建/编辑任务时按「产品+版本」精确校验；已发布版本只能回显，不能挂新任务。"""
    if not no:
        return ''
    try:
        row = get_plugin_db('version_plan').execute(
            "SELECT status FROM version_plan_versions WHERE version_no=? AND COALESCE(product_code,'')=?",
            (no, product or '')).fetchone()
    except Exception:
        return ''
    if not row:
        return '版本「%s / %s」不存在，请按产品+版本精确选择' % (product or '未指定', no)
    if (row['status'] or '') in ('已发布', '已归档'):
        return '版本「%s / %s」当前为「%s」，不能再挂新任务' % (product or '未指定', no, row['status'])
    return ''


def _version_options():
    """给 WBS 任务提供版本下拉：直接读版本规划插件库，只读不写。
    已发布/已归档版本保留用于历史任务回显，但标记只读，不能再选去新建任务。"""
    try:
        con = get_plugin_db('version_plan')
        rows = con.execute(
            "SELECT version_no, product_code, status FROM version_plan_versions "
            "ORDER BY CASE WHEN status IN ('已发布','已归档') THEN 1 ELSE 0 END, id DESC").fetchall()
        return [{'version_no': r['version_no'], 'product_code': r['product_code'] or '',
                 'status': r['status'],
                 'readonly': (r['status'] or '') in ('已发布', '已归档')} for r in rows]
    except Exception:
        return []


def _natural_key(code):
    """WBS 编号自然排序键：'1.10' → [1, '.', 10]，使 1.10 排在 1.2 之后（字典序会误排）"""
    return [int(p) if p.isdigit() else p for p in _re.split(r'(\d+)', str(code))]


# ============ v16.0.8.2：WBS 编号与父任务一致性 ============
# v17.8.25.0：编号是层级的唯一依据，所有写入路径统一走 _wbs_code_normalize +
# _check_code_change，避免出现「编号看着是子级、parent_id 却是根级」的幽灵行。
_WBS_CODE_RE = _re.compile(r'^\d+(?:\.\d+)*$')


def _wbs_code_normalize(code):
    """统一编号写法：去空格、全角点/顿号转半角点、去掉首尾点。"""
    s = (code or '').strip()
    s = _re.sub(r'\s+', '', s)
    for ch in ('．', '。', '，'):
        s = s.replace(ch, '.')
    return s.strip('.')


def _wbs_code_bad_reason(code):
    """返回编号不合法的原因；合法返回空串。"""
    if not code:
        return 'WBS 编号不能为空'
    if not _WBS_CODE_RE.match(code):
        return '编号只能用数字和点，形如 1、1.2、1.2.3（不支持字母、空格、连续点）'
    if len(code.split('.')) > 8:
        return '层级不能超过 8 级'
    return ''


def _wbs_parent_code(code):
    """1.5 → 1；没有点号（阶段行）→ 空串。"""
    code = (code or '').strip()
    return code.rsplit('.', 1)[0] if '.' in code else ''


def _wbs_is_descendant_code(child_code, parent_code):
    """按编号段判断亲子关系：1.5 / 1.5.2 是 1 的后代；1.10 不是 1.1 的后代。
    用「parent.」前缀而不是裸 startswith，避免 1.1 把 1.10 误认成子任务。"""
    child_code = (child_code or '').strip()
    parent_code = (parent_code or '').strip()
    return bool(parent_code) and child_code.startswith(parent_code + '.') \
        and len(child_code) > len(parent_code) + 1


def _resolve_parent_by_code(db, project_id, code, exclude_id=0):
    """按编号找直接父任务：1.5 的父编号是 1。父编号不存在时落到根级（0）。"""
    parent_code = _wbs_parent_code(code)
    if not parent_code:
        return 0
    row = db.execute('SELECT id FROM wbs_tasks WHERE project_id=? AND wbs_code=? AND id!=?',
                     (project_id, parent_code, exclude_id)).fetchone()
    return row['id'] if row else 0


def _ancestor_chain(db, project_id, tid, limit=10):
    """返回某条任务的祖先链（由近到远），带最新状态与进度。
    v17.8.25.0：三层以上时前端要把整条链都刷新，否则只改直接父任务、
    祖父任务那一行还停在旧值，看起来像“没同步”。"""
    out = []
    seen = set()
    cur = tid
    while cur and cur not in seen and len(out) < limit:
        seen.add(cur)
        row = db.execute('SELECT parent_id FROM wbs_tasks WHERE id=? AND project_id=?',
                         (cur, project_id)).fetchone()
        if not row or not row['parent_id']:
            break
        cur = row['parent_id']
        p = db.execute('SELECT id, wbs_code, status, progress FROM wbs_tasks WHERE id=?',
                       (cur,)).fetchone()
        if not p:
            break
        out.append({'id': p['id'], 'wbs_code': p['wbs_code'] or '',
                    'status': p['status'] or '未开始', 'progress': int(p['progress'] or 0)})
    return out


def _check_code_change(db, project_id, tid, old_code, new_code):
    """改编号前的整体校验：编号格式、自我嵌套、父编号缺失、成环。
    返回错误文案（空串表示通过）。v17.8.25.0 新增：
      1) 2.3.1 改成 2.3.1.5 这类「把自己挂到自己下面」直接拒绝——旧版会落成根级，
         编号却仍带点号，页面按编号缩进，形成看不见的幽灵父子行；
      2) 目标父编号不存在时拒绝，而不是默默落根级（要提层请直接改成 3 这类根级编号）；
      3) 目标父任务若是自己的后代，同样拒绝（避免 parent_id 成环）。"""
    reason = _wbs_code_bad_reason(new_code)
    if reason:
        return reason
    if _wbs_is_descendant_code(new_code, old_code):
        return f'不能把「{old_code}」改成自己的子编号「{new_code}」，任务不能挂在自己下面'
    parent_code = _wbs_parent_code(new_code)
    if not parent_code:
        return ''
    parent = db.execute('SELECT id, wbs_code FROM wbs_tasks WHERE project_id=? AND wbs_code=? AND id!=?',
                        (project_id, parent_code, tid)).fetchone()
    if not parent:
        return (f'父编号「{parent_code}」不存在。要放进已有父任务，请先建「{parent_code}」；'
                f'要提到根级，请直接用不带小数点的编号（如 3）')
    if _wbs_is_descendant_code(parent['wbs_code'], old_code) or parent['id'] == tid:
        return f'父编号「{parent_code}」在「{old_code}」的子任务里，不能这样挂（会形成循环层级）'
    return ''


def _reconcile_task_links(db, project_id):
    """按当前 WBS 编号校正全项目 parent_id。
    返回实际改动的行数；不改数据时零写入。
    典型场景：1.5 改成 2.6 后 parent_id 仍指向 1；或者先建 2.6、后建 2。
    v17.8.25.0：增加成环检测——按 parent_id 往上走一圈仍回到自己时判为环，
    这类行（历史脏数据）一律落到根级，避免上卷递归和页面缩进错乱。"""
    rows = db.execute('SELECT id, wbs_code, parent_id FROM wbs_tasks WHERE project_id=?',
                      (project_id,)).fetchall()
    if not rows:
        return 0
    by_code = {}
    for r in rows:
        code = (r['wbs_code'] or '').strip()
        if code and code not in by_code:
            by_code[code] = r['id']
    cur_parent = {r['id']: (r['parent_id'] or 0) for r in rows}
    changed = []
    for r in rows:
        code = (r['wbs_code'] or '').strip()
        parent_code = _wbs_parent_code(code)
        want = by_code.get(parent_code, 0) if parent_code else 0
        if want == (r['parent_id'] or 0):
            continue
        # 防御脏数据：父编号指向自己或形成环时不挂，落根级
        if want == r['id']:
            want = 0
        else:
            walk, seen = want, {r['id']}
            while walk and walk not in seen and len(seen) < 20:
                seen.add(walk)
                walk = cur_parent.get(walk, 0)
            if walk == r['id']:
                want = 0
        changed.append((want, r['id']))
    if changed:
        db.executemany('UPDATE wbs_tasks SET parent_id=? WHERE id=?', changed)
    return len(changed)


def _wbs_code_gaps(db, project_id):
    """检测 WBS 编号的三个问题：跳号、孤儿行、错挂行。
    只报告、不自动改编号：WBS 编号可能被外部计划引用，是否重排必须由用户决定。
    返回 [{'label': ..., 'missing': [...], 'count': n}]。
    v17.8.25.0：
      · 孤儿行——编号带点号但父编号不存在（挂在根级），页面会把它缩进成子级却没人管它；
      · 错挂行——parent_id 指着的父任务，编号并不是自己的上级（层级与归属两张皮）。
    """
    rows = db.execute('SELECT id, parent_id, wbs_code FROM wbs_tasks WHERE project_id=?',
                      (project_id,)).fetchall()
    by_id = {r['id']: r for r in rows}
    by_code = {(r['wbs_code'] or '').strip(): r for r in rows if (r['wbs_code'] or '').strip()}
    groups = {}
    for r in rows:
        groups.setdefault(r['parent_id'] or 0, []).append(r)
    out = []
    # 孤儿：编号自己带父编号，但父编号在库里没有对应任务
    orphans = []
    for r in rows:
        code = (r['wbs_code'] or '').strip()
        pcode = _wbs_parent_code(code)
        if pcode and pcode not in by_code:
            orphans.append(code)
    if orphans:
        head = '、'.join(orphans[:4])
        more = f' 等 {len(orphans)} 条' if len(orphans) > 4 else ''
        out.append({'parent': '根级', 'label': f'{head}{more}（父任务不存在，现挂在根级）',
                    'missing': [], 'count': len(orphans)})
    # 错挂：parent_id 指的人不是编号上的上级
    mislinked = []
    for r in rows:
        code = (r['wbs_code'] or '').strip()
        pcode = _wbs_parent_code(code)
        p = by_id.get(r['parent_id'] or 0)
        on_code = by_code.get(pcode)['id'] if pcode and pcode in by_code else 0
        if (p['id'] if p else 0) != on_code:
            mislinked.append(code)
    if mislinked:
        head = '、'.join(mislinked[:4])
        more = f' 等 {len(mislinked)} 条' if len(mislinked) > 4 else ''
        out.append({'parent': '根级', 'label': f'{head}{more}（父任务关系与编号不一致）',
                    'missing': [], 'count': len(mislinked)})
    for parent_id, items in groups.items():
        # 根级编号必须是不带小数点的 1、2、3；带点的孤儿行已在上面单独列出
        if (parent_id or 0) == 0:
            items = [r for r in items if '.' not in ((r['wbs_code'] or '').strip())]
            if not items:
                continue
        nums = []
        ok = True
        for r in items:
            code = (r['wbs_code'] or '').strip()
            # 根级用完整编号（1、2、3）；子级用最后一段（1.2.3 的 3）
            last = code if (parent_id or 0) == 0 else (code.rsplit('.', 1)[-1] if code else '')
            if not last.isdigit():
                ok = False
                break
            nums.append(int(last))
        if not ok or not nums:
            continue
        n = len(items)
        missing = [i for i in range(1, n + 1) if i not in nums]
        if not missing:
            continue
        parent = by_id.get(parent_id)
        prefix = (parent['wbs_code'] or '').strip() if parent else ''
        codes = [f'{prefix}.{i}' if prefix else str(i) for i in missing]
        if len(codes) == 1:
            label = codes[0]
        else:
            label = f'{codes[0]}–{codes[-1]}'
        out.append({'parent': prefix or '根级', 'label': label,
                    'missing': codes, 'count': len(codes)})
    return out


def _compact_wbs_codes(db, project_id):
    """把当前父子树按同级顺序重排成连续编号：1、2、3 / 1.1、1.2 / 1.2.1…
    只改 wbs_code，不改 parent_id。先写临时编号，避免新旧编号在同一事务里互相占用。
    返回改动条数；顺序按原编号自然排序，保持用户当前的阅读顺序。
    """
    rows = db.execute('SELECT id, parent_id, wbs_code FROM wbs_tasks WHERE project_id=?',
                      (project_id,)).fetchall()
    if not rows:
        return 0
    kids = {}
    for r in rows:
        kids.setdefault(r['parent_id'] or 0, []).append(r)
    mapping = {}
    seen = set()

    def walk(parent_id, prefix, depth=0):
        if depth > 20 or parent_id in seen:
            return
        seen.add(parent_id)
        items = sorted(kids.get(parent_id, []),
                       key=lambda r: (_natural_key((r['wbs_code'] or '').strip()), r['id']))
        for idx, r in enumerate(items, 1):
            code = f'{prefix}.{idx}' if prefix else str(idx)
            mapping[r['id']] = code
            walk(r['id'], code, depth + 1)

    walk(0, '')
    old_by_id = {r['id']: (r['wbs_code'] or '').strip() for r in rows}
    changed = [(rid, code) for rid, code in mapping.items() if old_by_id.get(rid, '') != code]
    if not changed:
        return 0
    # 先全部搬到临时编号，避免 1.6→1.3 时 1.3 还在旧位置
    for idx, (rid, code) in enumerate(changed):
        db.execute('UPDATE wbs_tasks SET wbs_code=? WHERE id=?', (f'__wbs_tmp_{idx}_{rid}', rid))
    for rid, code in changed:
        db.execute('UPDATE wbs_tasks SET wbs_code=? WHERE id=?', (code, rid))
    db.commit()
    return len(changed)


def _renumber_subtree(db, project_id, tid, old_code, new_code):
    """改编号时把整棵子树一起迁移，保持“编号即层级”。
    1.5 → 2.6，则 1.5.1 → 2.6.1、1.5.1.3 → 2.6.1.3。
    返回 (updates, error)。updates 为 [(new_code, task_id), ...]，第一项是任务自身。
    任何目标编号与项目里其它任务冲突时整体拒绝，不做半截修改。"""
    all_rows = db.execute('SELECT id, wbs_code FROM wbs_tasks WHERE project_id=?',
                          (project_id,)).fetchall()
    subtree = [(r['id'], (r['wbs_code'] or '').strip()) for r in all_rows
               if r['id'] == tid or _wbs_is_descendant_code(r['wbs_code'], old_code)]
    subtree_ids = {x[0] for x in subtree}
    # 只和「不参与本次迁移」的任务比重名；子树内部整体平移，旧编号会一起让出来
    other_codes = {((r['wbs_code'] or '').strip()) for r in all_rows
                   if r['id'] not in subtree_ids}
    proposed = []
    for row_id, code in subtree:
        if row_id == tid:
            proposed.append((new_code, row_id))
        else:
            proposed.append((new_code + code[len(old_code):], row_id))
    seen = set()
    for code, row_id in proposed:
        if not code:
            return [], 'WBS 编号不能为空'
        bad = _wbs_code_bad_reason(code)
        if bad:
            return [], f'调整后的编号「{code}」不合法：{bad}'
        if code in seen:
            return [], f'调整后会出现重复编号「{code}」，请换一个编号'
        seen.add(code)
        if code in other_codes:
            return [], f'编号「{code}」已被其它任务占用，整棵子树未做修改'
    return proposed, ''


def _save_upload(file_storage, subdir='wbs'):
    """保存上传文件到 uploads/<subdir>/，返回相对路径"""
    if not file_storage or not file_storage.filename:
        return ''
    import os, time
    upload_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads', subdir)
    os.makedirs(upload_dir, exist_ok=True)
    fname = time.strftime('%Y%m%d%H%M%S_') + os.path.basename(file_storage.filename)
    safe = ''.join(c for c in fname if c.isalnum() or c in '._-（）') or ('upload_%d' % int(time.time()))
    # v17.10.0.4：同一秒上传同名文件时原来会覆盖前一个文件，任务附件列表里还会出现两条同路径，
    # 表现为「传了两个，点开都是后一个」。这里改成自动加序号，不覆盖已有文件。
    stem, ext = os.path.splitext(safe)
    cand, i = safe, 1
    while os.path.exists(os.path.join(upload_dir, cand)):
        cand = '%s-%d%s' % (stem, i, ext)
        i += 1
    file_storage.save(os.path.join(upload_dir, cand))
    return f'{subdir}/{cand}'


@blueprint.route('/wbs/<int:pid>/task/add', methods=['POST'])
def wbs_task_add(pid):
    """新增任务（v12.5.10）：仅管理员/平台管理员可操作（普通用户通过导入Excel添加）；
    同项目内 WBS 编号不允许重复。"""
    if session.get('user_role') not in ('admin', 'platform_admin'):
        flash('仅管理员和平台管理员可添加任务，普通用户可通过导入Excel添加任务', 'error')
        return redirect(request.referrer or url_for('wbs.wbs_projects'))
    db = get_db()
    code = _wbs_code_normalize(request.form.get('wbs_code'))
    name = (request.form.get('name') or '').strip()
    # v13.0.0.35：编号与名称必填；日期必须真实且结束不早于开始；进度非数字不再 500
    if not code or not name:
        flash('WBS编号和任务名称不能为空', 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    bad = _wbs_code_bad_reason(code)
    if bad:
        flash(bad, 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    start_date = (request.form.get('plan_start') or '').strip()
    end_date = (request.form.get('plan_end') or '').strip()
    for f, v in (('计划开始', start_date), ('计划结束', end_date)):
        if v:
            try:
                datetime.strptime(v, '%Y-%m-%d')
            except ValueError:
                flash(f'{f}日期格式无效，应为 YYYY-MM-DD', 'error')
                return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    if start_date and end_date and end_date < start_date:
        flash('计划结束不能早于计划开始', 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    try:
        progress = int(float((request.form.get('progress') or '0').strip() or 0))
    except (TypeError, ValueError):
        progress = 0
    progress = max(0, min(100, progress))
    task_status, progress = _normalize_task_state(
        (request.form.get('status') or '未开始').strip(), progress)
    try:
        parent_id = int(request.form.get('parent_id') or 0)
    except (TypeError, ValueError):
        parent_id = 0
    dup = db.execute('SELECT id, name FROM wbs_tasks WHERE project_id=? AND wbs_code=?',
                     (pid, code)).fetchone()
    if dup:
        flash(f'WBS编号「{code}」已存在（任务：{dup["name"]}），请使用不同编号', 'error')
        return redirect(request.referrer or url_for('wbs.wbs_projects'))
    # v17.8.25.0：带点号的编号必须有对应父任务，否则页面会缩进成子级却没人汇总
    if '.' in code:
        pcode = code.rsplit('.', 1)[0]
        if not db.execute('SELECT id FROM wbs_tasks WHERE project_id=? AND wbs_code=?',
                          (pid, pcode)).fetchone():
            flash(f'父编号「{pcode}」不存在：请先建父任务，或把编号改成不带小数点的根级编号', 'error')
            return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    attach_file = request.files.get('attachment')
    req_len = request.content_length or 0
    if attach_file and attach_file.filename and req_len > MAX_UPLOAD_BYTES + 2048:
        flash(f'附件超过 50MB 上限（约 {req_len // 1024 // 1024}MB），未上传，请压缩后再试', 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    attach = _save_upload(attach_file, 'wbs')
    task_type = (request.form.get('task_type') or '').strip()
    demand_no = (request.form.get('demand_no') or '').strip()
    version_no = (request.form.get('version_no') or '').strip()
    version_product = (request.form.get('version_product') or '').strip()
    version_mode = (request.form.get('version_mode') or '').strip()
    if version_mode not in ('demand', 'explicit', 'none'):
        version_mode = 'explicit' if version_no else ('demand' if demand_no else 'none')
    if version_mode == 'explicit':
        if not version_no:
            version_mode = 'demand' if demand_no else 'none'
        else:
            verr = _check_version_ref(version_no, version_product)
            if verr:
                flash(verr, 'error')
                return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    else:
        version_no, version_product = '', ''
    _cur = db.execute('''INSERT INTO wbs_tasks
        (project_id, wbs_code, parent_id, name, work_content, owner, collaborators,
         plan_start, plan_end, deliverable, priority, attachment_path, status, progress,
         version_no, version_product, version_mode, task_type, demand_no, dates_auto)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (pid, code, parent_id, name,
         request.form.get('work_content',''), _to_username(request.form.get('owner','')),
         _collab_text(request.form.get('collaborators','')),
         start_date, end_date,
         request.form.get('deliverable',''), request.form.get('priority','P2中'),
         attach, task_status, progress,
         version_no, version_product, version_mode, task_type, demand_no,
         0 if (start_date or end_date) else 1))
    new_tid = _cur.lastrowid or 0
    log_operation('WBS', '新增任务', f'P{pid} {request.form.get("name","")}',
                  session.get('username','admin'), project_id=pid, task_id=new_tid, db=db)
    db.commit()
    # v16.0.8.2：新建父任务后，把此前因父编号不存在而落在根级的同编号子任务接回来
    if _reconcile_task_links(db, pid):
        db.commit()
    if parent_id:
        try:
            _rollup_by_parent(db, int(parent_id))
        except Exception as e:
            print('=== rollup after add ===', e)
    return redirect(url_for('wbs.wbs_project_detail', pid=pid))


@blueprint.route('/wbs/task/<int:tid>/delete', methods=['POST'])
def wbs_task_delete(tid):
    db = get_db()
    t = db.execute('SELECT * FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
    if not t:
        flash('任务不存在', 'error')
        return redirect(url_for('wbs.wbs_projects'))
    if not _wbs_is_admin() and not _wbs_is_project_owner(db, t['project_id']):
        flash('只有项目负责人、管理员和平台管理员可以删除任务', 'error')
        return redirect(request.referrer or url_for('wbs.wbs_projects'))
    if t:
        # v16.0.8.2：递归只收「编号确实挂在当前父编号下」的后代。
        # 历史脏数据里 1.5 改成 2.6 但 parent_id 仍指向 1，这类行只解除旧关联、不跟着删除。
        stale_children = []

        def collect(pid, parent_code):
            ids = [pid]
            for row in db.execute('SELECT id, wbs_code FROM wbs_tasks WHERE parent_id=?',
                                  (pid,)).fetchall():
                if _wbs_is_descendant_code(row['wbs_code'], parent_code):
                    ids.extend(collect(row['id'], (row['wbs_code'] or '').strip()))
                else:
                    stale_children.append(row['id'])
            return ids

        ids = collect(tid, (t['wbs_code'] or '').strip())
        # 需求已经在需求工单结项（含 WBS 完成结项）时，任务就是结项依据的一部分，不允许删。
        _dnos = {(r['demand_no'] or '').strip() for r in db.execute(
            'SELECT demand_no FROM wbs_tasks WHERE id IN (%s)' % ','.join('?' * len(ids)), tuple(ids)).fetchall()}
        _dnos.discard('')
        if _dnos:
            try:
                _dcon = get_plugin_db('demand_order')
                _hit = _dcon.execute(
                    "SELECT no FROM demand_order_orders WHERE TRIM(COALESCE(no,'')) IN (%s) "
                    "AND (status='已关闭' OR COALESCE(status,'')='已发布')" % ','.join('?' * len(_dnos)),
                    tuple(sorted(_dnos))).fetchall()
                if _hit:
                    flash('任务关联的需求「%s」已经结项，任务不能再删：结项依据要能追溯回这些交付。'
                          '如确需调整，请先到需求工单恢复需求。' % '、'.join(sorted({r['no'] for r in _hit})), 'error')
                    return redirect(request.referrer or url_for('wbs.wbs_project_detail', pid=t['project_id']))
            except Exception:
                pass
        _init_recycle_tables()
        child_rows = db.execute('SELECT * FROM wbs_tasks WHERE id IN (%s) AND id != ? ORDER BY id'
                                % ','.join('?' * len(ids)), tuple(ids) + (tid,)).fetchall()
        rid = _insert_recycle(db, 'task', tid, t['name'],
                              {'task': dict(t), 'children': [dict(c) for c in child_rows]},
                              session.get('username', ''))
        moved = _move_attachments_to_recycle(db, ids, rid)
        db.execute('DELETE FROM wbs_tasks WHERE id IN (%s)' % ','.join('?' * len(ids)), tuple(ids))
        if stale_children:
            db.execute('UPDATE wbs_tasks SET parent_id=0 WHERE id IN (%s)'
                       % ','.join('?' * len(stale_children)), tuple(stale_children))
        db.commit()
        # v13.0.0.22：删掉子任务后，父任务状态按剩下的子任务重新上卷
        if t['parent_id']:
            _rollup_by_parent(db, t['parent_id'])
            # v17.8.25.0：被删子树的时间窗口也要从父任务上收掉
            _refresh_dates_up(db, t['parent_id'])
        detach_note = f'，另有{len(stale_children)}条编号已改走的旧关联已解除' if stale_children else ''
        log_operation('WBS', '删除任务',
                      f'删除任务#{tid}「{t["name"]}」及{len(ids) - 1}个子任务→回收站(rid={rid}, 附件{moved}个){detach_note}',
                      session.get('username', ''), project_id=t['project_id'], task_id=tid)
        flash(f'任务「{t["name"]}」已移入回收站（保留7天，可恢复）', 'success')
    return redirect(url_for('wbs.wbs_project_detail', pid=t['project_id'] if t else 0))


@blueprint.route('/wbs/<int:pid>/compact-codes', methods=['POST'])
def wbs_compact_codes(pid):
    """按当前父子树把 WBS 编号重排成连续编号（用户显式触发，不自动改）。"""
    db = get_db()
    if not _wbs_is_project_owner(db, pid):
        flash('只有项目负责人或管理员可以整理 WBS 编号', 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    # 先按编号把 parent_id 对账一次，避免历史脏关联让重排按错的树走
    if _reconcile_task_links(db, pid):
        db.commit()
    gaps = _wbs_code_gaps(db, pid)
    if not gaps:
        flash('当前 WBS 编号已经连续，无需整理', 'success')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    changed = _compact_wbs_codes(db, pid)
    _reconcile_task_links(db, pid)
    db.commit()
    _reconcile_project_rollups(db, pid)
    log_operation('WBS', '整理编号',
                  f'P{pid} 按父子树重排 {changed} 条 WBS 编号（原跳号 {sum(g["count"] for g in gaps)} 个）',
                  session.get('username', ''), project_id=pid)
    flash(f'已按当前父子关系重排 {changed} 条 WBS 编号，编号恢复连续', 'success')
    return redirect(url_for('wbs.wbs_project_detail', pid=pid))


@blueprint.route('/wbs/download/<path:filename>')
def wbs_download(filename):
    """产出物附件下载：仅项目成员或管理员（v12.5.11 加鉴权）"""
    import os
    db = get_db()
    row = db.execute("SELECT id FROM wbs_tasks WHERE attachment_path LIKE ? LIMIT 1",
                     (f'%{filename}%',)).fetchone()
    if not row:
        return '文件不存在', 404
    t = db.execute('SELECT * FROM wbs_tasks WHERE id=?', (row['id'],)).fetchone()
    if not t or not _wbs_task_perms(db, t)['download']:
        return '无权限下载该附件', 403
    upload_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads')
    # v17.10.0.3：明确按附件下载（原来 inline，部分浏览器不弹下载进度条，用户以为点了没反应）
    return send_from_directory(upload_dir, filename, as_attachment=True)


def _build_import_preview(db, pid, parsed, errors):
    """v13.0.0.22：导入前差异预览（P0）。只读，不写库。"""
    sys_rows = db.execute(
        'SELECT id, wbs_code, name, status, progress, attachment_path, notes FROM wbs_tasks WHERE project_id=?',
        (pid,)).fetchall()
    by_code = {r['wbs_code']: r for r in sys_rows if r['wbs_code']}
    parsed_codes = set(p[1] for p in parsed)
    add, upd, missing = [], [], []
    for (row_idx, code, name, work_content, owner, collab,
         p_start, p_end, deliverable, status, progress, remark) in parsed:
        old = by_code.get(code)
        if old is None:
            add.append({'code': code, 'name': name})
            continue
        warn = []
        if (old['name'] or '').strip() != name:
            warn.append('任务名会被改写（原：%s）' % (old['name'] or '（空）'))
        if old['attachment_path']:
            warn.append('这条任务已有产出物，文件仍挂在这条任务上')
        if (old['notes'] or '').strip():
            warn.append('这条任务已有进展流水，流水保留但任务含义可能变化')
        if (old['status'] or '未开始') != status:
            warn.append('状态 %s → %s' % (old['status'] or '未开始', status))
        if (old['progress'] or 0) != progress:
            warn.append('进度 %s%% → %s%%' % (old['progress'] or 0, progress))
        upd.append({'code': code, 'name': name, 'old_name': old['name'] or '', 'warn': warn})
    for code, r in by_code.items():
        if code not in parsed_codes:
            missing.append({'code': code, 'name': r['name'], 'has_att': bool(r['attachment_path'])})
    # 疑似改编号：文件里新增了某个编号，同时某个老编号消失了，且两边名称完全一样
    suspects = []
    for a in add:
        for m in missing:
            if (a['name'] or '').strip() and a['name'].strip() == (m['name'] or '').strip():
                suspects.append({'from': m['code'], 'to': a['code'], 'name': a['name']})
    risky = [u for u in upd if u['warn']]
    return jsonify({
        'ok': not errors,
        'errors': errors[:10],
        'moreErrors': max(0, len(errors) - 10),
        'add': add, 'update': upd, 'missing': missing, 'suspects': suspects,
        'risky': len(risky),
        'counts': {'add': len(add), 'update': len(upd), 'missing': len(missing), 'risky': len(risky)},
    })


def _parse_wbs_rows(ws):
    """v13.0.0.22：Excel 解析与校验从 wbs_import 抽出，「正式导入」与「导入前预览」共用同一套规则，
    保证预览看到的结果和真正写库的结果一致。"""
    parsed = []    # [(row_idx, code, name, work_content, owner, collab, p_start, p_end,
    #               deliverable, status, progress, remark)]
    errors = []    # 格式错误清单：'第 N 行：计划开始「xxx」无法识别为日期'
    unmatched_owners = []  # v13.0.0.13：负责人文本未匹配到平台用户的行，导入后提示
    row_idx = 1    # Excel 行号（表头占第 1 行，数据从第 2 行起）

    def _cell(r, i):
        # v13.0.0.26：安全取列。用户上传的 Excel 列数不足（例如只有「编号/名称」两列）时，
        # 原实现直接 row[i] 会抛 IndexError，整个导入 500。缺列一律按空值处理。
        return r[i] if i < len(r) else None

    for row in ws.iter_rows(min_row=2, values_only=True):  # 第1行表头
        row_idx += 1
        if not row or not row[0]:
            continue
        code = str(row[0]).strip()
        name = str(_cell(row, 1) or '').strip()
        if not name:
            continue
        if len(row) < 3:
            # 连「工作内容」列都没有，说明不是平台模板：拒绝而不是静默建出一批空任务
            errors.append('第 %d 行：只有 %d 列，列数不足，请先下载最新模板（11 列）再填写'
                          % (row_idx, len(row)))
            continue
        work_content = str(_cell(row, 2) or '').strip()
        owner_raw = str(_cell(row, 3) or '').strip()
        # v13.0.0.13：用户仍填人名，落库前翻译为平台账号；未匹配/多人填写保留原文
        owner, owner_stat = _to_username_info(owner_raw)
        if owner_stat in ('unmatched', 'multi'):
            unmatched_owners.append((row_idx, owner_raw))
        collab = str(_cell(row, 4) or '').strip()
        p_start = _fmt_date(_cell(row, 5))
        p_end = _fmt_date(_cell(row, 6))
        if _cell(row, 5) is not None and str(_cell(row, 5)).strip() != '' and p_start is None:
            errors.append('第 %d 行：计划开始「%s」无法识别为日期，支持 2026-11-05 / 2026/11/05 / 2026.11.05 / 2026年11月5日 / 20261105'
                          % (row_idx, str(_cell(row, 5)).strip()))
        if _cell(row, 6) is not None and str(_cell(row, 6)).strip() != '' and p_end is None:
            errors.append('第 %d 行：计划结束「%s」无法识别为日期（格式同上）'
                          % (row_idx, str(_cell(row, 6)).strip()))
        if p_start and p_end and p_start > p_end:
            errors.append('第 %d 行：计划开始 %s 晚于计划结束 %s' % (row_idx, p_start, p_end))
        deliverable = str(_cell(row, 7) or '').strip()
        # 新旧格式识别：第9列（索引8）是状态关键字 → 新 12 列格式（状态|进度|备注）
        # 旧 9 列格式：第9列（索引8）是备注（任意文本）
        _c8 = _cell(row, 8)
        is_new = str(_c8).strip() in ('未开始', '进行中', '已完成', '阻塞')
        if is_new:
            status = str(_c8).strip()
            remark = str(_cell(row, 10) or '').strip()
            raw_p = (str(_cell(row, 9)).strip() if _cell(row, 9) is not None else '')
            # v12.7.10.10：进度列留空是常态（Excel 里刚排的任务还没填），默认按 0 处理，不再报错
            if not raw_p:
                progress = 0
            else:
                try:
                    progress = int(float(raw_p.rstrip('%').strip()))
                except Exception:
                    # 兼容 "50%" / "50 ％" / "５０" / "完成一半" 之类
                    import re as _re
                    m = _re.search(r'\d+', raw_p)
                    if m:
                        progress = int(m.group(0))
                    else:
                        errors.append('第 %d 行：进度「%s」无法识别为 0-100 的数字（留空则按 0 处理）'
                                      % (row_idx, raw_p))
                        progress = 0
        else:
            status = ''
            remark = str(_c8 or '').strip()
            progress = 0
        if status not in ('未开始', '进行中', '已完成', '阻塞'):
            status = '未开始'
        progress = max(0, min(100, progress))
        # 导入也要收敛状态/进度：Excel 里「已完成 55%」不能直接落库，
        # 否则父任务会按状态显示 100%，和子任务进度对不上。
        status, progress = _normalize_task_state(status, progress)
        parsed.append((row_idx, code, name, work_content, owner, collab,
                       p_start, p_end, deliverable, status, progress, remark))
    # v13.0.0.22：同一文件里编号重复直接拒绝（否则同一行会被覆盖两次，产出物归属更乱）
    seen_codes = {}
    for item in parsed:
        code = item[1]
        if code in seen_codes:
            errors.append('第 %d 行：WBS 编号「%s」在本文件里重复（第 %d 行已经用过），同一编号只能出现一次'
                          % (item[0], code, seen_codes[code]))
        else:
            seen_codes[code] = item[0]
    return parsed, errors, unmatched_owners


@blueprint.route('/wbs/<int:pid>/import', methods=['POST'])
def wbs_import(pid):
    """导入 WBS。列：WBS编号|阶段/任务|工作内容|负责人|协作/支撑|计划开始|计划结束|交付物/判定标准|状态|进度|备注
    兼容旧 9 列格式（无状态/进度，备注在第 9 列）。
    管理员导入：已存在 WBS 编号 → 更新该任务（批量更新模式）；新编号 → 新增。
    普通用户导入：只能新增（待审批），已存在编号跳过。"""
    db = get_db()
    proj = db.execute('SELECT approval_status FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not proj:
        flash('项目不存在', 'error')
        return redirect(url_for('wbs.wbs_projects'))
    if session.get('user_role') not in ('admin', 'platform_admin'):
        # v13.0.0.22：导入 Excel 收口为「管理员 + 项目负责人」，参与人员与其他成员不再可导入
        if not _wbs_is_project_owner(db, pid):
            flash('导入 Excel 仅对管理员和项目负责人开放；参与人员与其他成员不能导入，需要调整任务请找项目负责人或管理员', 'error')
            return redirect(url_for('wbs.wbs_project_detail', pid=pid))
        if proj['approval_status'] != '已通过':
            flash('项目待审批通过后才能导入任务', 'error')
            return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    f = request.files.get('file')
    if not f:
        flash('请选择文件', 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    import openpyxl
    # v12.7.10.18 修复：上传 CSV / 改了后缀的文本 / 损坏文件时，openpyxl 会抛 BadZipFile 直接 500
    try:
        wb = openpyxl.load_workbook(f, data_only=True)
    except Exception:
        flash('文件打不开：请上传 Excel（.xlsx）格式的 WBS 导入模板（CSV 请先用 Excel 另存为 .xlsx）', 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    ws = wb.active
    db = get_db()
    is_admin = session.get('user_role') in ('admin', 'platform_admin')
    # v13.0.0.22：项目负责人也能导入更新自己项目的任务（新增仍按待审批口径）
    can_update = is_admin or _wbs_is_project_owner(db, pid)
    approval = '已通过' if is_admin else '待审批'
    # 已存在的 WBS 编号 → 任务 id（管理员更新用）
    def _load_existing():
        m = {}
        for r in db.execute('SELECT id, wbs_code FROM wbs_tasks WHERE project_id=?', (pid,)).fetchall():
            if r['wbs_code']:
                m[r['wbs_code']] = r['id']
        return m
    existing = _load_existing()
    inserted = []  # (row_id, wbs_code)
    updated = []   # (row_id, wbs_code)
    skip = 0
    risky_att = 0   # v13.0.0.22：名称被改写、但该任务还挂着产出物/进展流水的条数
    renamed = 0
    # ===== v12.7.6 预检：先全量解析校验，任何一行有问题都不写库（冗余设计）=====
    parsed, errors, unmatched_owners = _parse_wbs_rows(ws)
    # ===== v13.0.0.22（P0）：导入前预览，只算差异、不写库 =====
    if request.form.get('preview') or request.args.get('preview'):
        return _build_import_preview(db, pid, parsed, errors)
    if errors:
        head = '导入未执行：发现 %d 处格式问题，请修正后重新导入。' % len(errors)
        for e in errors[:10]:
            head += ' ｜ ' + e
        if len(errors) > 10:
            head += ' ｜ …共 %d 处' % len(errors)
        flash(head, 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    # ===== 预检通过，正式写入 =====
    # v17.10.0.4：并发/双击导入原来会各自按读到的 existing 写库，实测 4 个并发把 50 行写成 200 行。
    # 这里用 BEGIN IMMEDIATE 串行化，并在事务内重读已有编号，第二个导入自然走「更新/跳过」。
    for _attempt in range(3):
        try:
            db.execute('BEGIN IMMEDIATE')
            break
        except sqlite3.OperationalError:
            time.sleep(0.15)
    else:
        flash('导入未执行：数据库正忙，请稍后重试', 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    existing = _load_existing()
    # v13.0.0.21：写库前先把「导入前的计划」落一份快照，供用户对照/回退
    snapshot_name = _save_import_snapshot(db, pid)
    for (row_idx, code, name, work_content, owner, collab,
         p_start, p_end, deliverable, status, progress, remark) in parsed:
        if code in existing:
            if can_update:
                # 批量更新：替换内容、状态、进度、备注（保留审批状态、进展、产出物、附件）
                _old = db.execute('SELECT name, attachment_path, notes FROM wbs_tasks WHERE id=?',
                                  (existing[code],)).fetchone()
                if _old and (_old['name'] or '').strip() != name:
                    renamed += 1
                    if _old['attachment_path'] or (_old['notes'] or '').strip():
                        risky_att += 1
                db.execute('''UPDATE wbs_tasks SET name=?, work_content=?, owner=?, collaborators=?,
                    plan_start=?, plan_end=?, deliverable=?, remark=?, status=?, progress=?,
                    dates_auto=? WHERE id=?''',
                    (name, work_content, owner, _collab_text(collab), p_start, p_end, deliverable, remark,
                     status, progress, 0 if (p_start or p_end) else 1, existing[code]))
                updated.append((existing[code], code))
            else:
                skip += 1
            continue
        cur = db.execute('''INSERT INTO wbs_tasks
            (project_id, wbs_code, parent_id, name, work_content, owner, collaborators,
             plan_start, plan_end, deliverable, status, progress, approval_status, remark, dates_auto)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (pid, code, 0, name, work_content, owner, _collab_text(collab), p_start, p_end, deliverable,
             status, progress, approval, remark, 0 if (p_start or p_end) else 1))
        inserted.append((cur.lastrowid, code))
        existing[code] = cur.lastrowid
    # 第二遍：按 WBS 编号补挂父子关系（新增与更新的行都重挂，父行必然已存在）
    touched = inserted + updated
    for row_id, code in touched:
        if '.' in code:
            parent_code = code.rsplit('.', 1)[0]
            parent = db.execute('SELECT id FROM wbs_tasks WHERE project_id=? AND wbs_code=?',
                                (pid, parent_code)).fetchone()
            if parent:
                db.execute('UPDATE wbs_tasks SET parent_id=? WHERE id=?', (parent['id'], row_id))
    db.commit()
    # v17.8.25.0：导入里父编号缺失的行不阻断导入，但结果里要点明（页面也会标「父任务缺失」）
    orphan_codes = []
    for row_id, code in touched:
        if '.' in code:
            pc = code.rsplit('.', 1)[0]
            if not db.execute('SELECT 1 FROM wbs_tasks WHERE project_id=? AND wbs_code=?',
                              (pid, pc)).fetchone():
                orphan_codes.append(code)
    orphan_note = ''
    if orphan_codes:
        _h = '、'.join(orphan_codes[:6])
        _m = f' 等 {len(orphan_codes)} 条' if len(orphan_codes) > 6 else ''
        orphan_note = (f'<br>另有 {len(orphan_codes)} 条任务的父编号不存在（{_h}{_m}），'
                       f'已暂时挂在根级并标为「父任务缺失」；补齐父任务后会自动挂回去。')
    # 导入后同步父任务时间：让阶段时间自动覆盖所有子任务
    for row_id, code in touched:
        _sync_parent_dates(db, row_id)
    # v13.0.0.22：导入改了子任务状态后，父任务状态按事实重新上卷
    for row_id, code in touched:
        _rollup_parent_status(db, row_id)
    if snapshot_name:
        flash(f'导入前的计划已自动备份：{snapshot_name}（页面顶部可下载，也可在服务器 uploads/snapshots 里找回）', 'success')
    if can_update:
        parts = [f'新增 {len(inserted)} 条' + ('' if (is_admin or not inserted) else '（待管理员审批）')]
        if updated:
            parts.append(f'更新 {len(updated)} 条')
        if skip:
            parts.append(f'跳过 {skip} 条')
        msg = '导入完成：' + '，'.join(parts) + '。'
        if risky_att:
            msg += f' 注意：有 {risky_att} 条任务的任务名被改写，但它们原有的产出物/进展流水仍挂在这条任务上，请到列表逐条核对是否对应。'
        elif renamed:
            msg += f' 本次有 {renamed} 条任务名被改写（这些任务没有产出物，风险较小）。'
        if unmatched_owners:
            picks = '、'.join(f'第{r}行「{n}」' for r, n in unmatched_owners[:8])
            more = f' 等 {len(unmatched_owners)} 处' if len(unmatched_owners) > 8 else ''
            msg += f'<br>以下负责人未匹配到平台用户，已按原文保存：{picks}{more}。可在任务行内编辑中改为平台人员。'
        msg += orphan_note
        flash(msg, 'success')
        log_operation('WBS', '导入任务', f'P{pid} 新增{len(inserted)} 更新{len(updated)} 跳过{skip}', session.get('username','admin'), project_id=pid)
    else:
        msg = (f'成功导入 {len(inserted)} 条任务' + (f'，跳过 {skip} 条已存在的任务' if skip else '')
               + '，等待管理员审批通过后才能编辑状态、进度、进展和产出物。')
        if unmatched_owners:
            picks = '、'.join(f'第{r}行「{n}」' for r, n in unmatched_owners[:8])
            more = f' 等 {len(unmatched_owners)} 处' if len(unmatched_owners) > 8 else ''
            msg += f'<br>以下负责人未匹配到平台用户，已按原文保存：{picks}{more}。'
        msg += orphan_note
        flash(msg, 'success')
    return redirect(url_for('wbs.wbs_project_detail', pid=pid, snapshot=snapshot_name))


# ============ v9.4 行内编辑 AJAX 接口 ============

def _sync_project_status(db, pid):
    """项目状态按任务事实收敛：全部完成就收口，避免版本 100% 项目还“进行中”。"""
    if not pid:
        return
    rows = db.execute("SELECT status, progress FROM wbs_tasks WHERE project_id=? "
                      "AND COALESCE(status,'') NOT IN ('已取消')", (pid,)).fetchall()
    if not rows:
        return
    done = all((r['status'] or '') == '已完成' or int(r['progress'] or 0) >= 100 for r in rows)
    started = any((r['status'] or '') not in ('未开始', '') or int(r['progress'] or 0) > 0 for r in rows)
    target = '已完成' if done else ('进行中' if started else '未开始')
    db.execute("UPDATE wbs_projects SET status=? WHERE id=? "
               "AND COALESCE(status,'') NOT IN ('已归档')", (target, pid))
    db.commit()


@blueprint.route('/wbs/task/<int:tid>/inline', methods=['POST'])
def wbs_task_inline(tid):
    """单元格行内保存（v17.9.2.0 项目/任务两级权限；v17.9.31.0 内容字段上收）。
    - 管理员：全部字段
    - 项目负责人：本项目任务的结构、内容与执行字段
    - 任务负责人：本人任务的状态、进度、备注
    - 任务协作人：不改行内字段，只登记进展、上传附件
    - 其他：只读"""
    import json
    db = get_db()
    t = db.execute('SELECT * FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
    if not t:
        return jsonify({'ok': False, 'msg': '任务不存在'}), 404
    data = request.get_json(silent=True) or {}
    field = data.get('field')
    value = data.get('value', '')
    # v17.10.0.4：field/value 传对象或数组时，后面会拿去做 strip/字典取值，直接 500。
    # 这里统一挡成 400，避免前端异常值把页面变成 500 错误页。
    if not isinstance(field, str) or not field:
        return jsonify({'ok': False, 'msg': '字段名不合法'}), 400
    if isinstance(value, (dict, list, tuple, bool)):
        return jsonify({'ok': False, 'msg': '字段值格式不正确'}), 400
    admin = _wbs_is_admin()
    project_owner = _wbs_is_project_owner(db, t['project_id'])
    task_owner = _wbs_task_is_owner(t)
    editable_admin = {'wbs_code','name','work_content','owner','collaborators',
                      'plan_start','plan_end','deliverable','status','progress','remark',
                      'version_no','version_product','task_type','demand_no'}
    if admin:
        allowed = editable_admin
    elif project_owner or task_owner:
        okp, msgp = _wbs_project_approved(db, t['project_id'])
        if not okp:
            return jsonify({'ok': False, 'msg': msgp}), 403
        if t['approval_status'] != '已通过':
            return jsonify({'ok': False, 'msg': '任务待审批通过后才能编辑'}), 403
        if project_owner:
            allowed = editable_admin
        else:
            allowed = {'status', 'progress', 'remark'}
            if field not in allowed:
                return jsonify({'ok': False,
                                'msg': '任务负责人只能修改本人任务的状态、进度和备注；工作内容、交付物标准、编号、名称、负责人、协作人和计划日期请联系项目负责人'}), 403
    else:
        return jsonify({'ok': False, 'msg': '只有项目负责人、任务负责人或管理员可修改'}), 403
    if field not in allowed:
        return jsonify({'ok': False, 'msg': '无权限修改此字段'}), 403
    # v17.8.22：父任务不能在子任务未完成时先置“已完成”（否则层级汇总和进度口径都会互相矛盾）
    if (field == 'status' and value == '已完成') or (field == 'progress' and str(value).strip() in ('100', '100.0')):
        kids = db.execute(
            "SELECT COUNT(*) AS c FROM wbs_tasks WHERE parent_id=? AND COALESCE(status,'') NOT IN ('已完成','已取消')",
            (tid,)).fetchone()
        if kids and kids['c']:
            return jsonify({'ok': False,
                            'msg': '还有 %d 个子任务未完成，父任务不能先标记完成；请先完成或取消子任务（子任务全部完成后父任务会自动汇总）' % kids['c']}), 400
    version_extra = {}
    if field in ('version_no', 'version_product'):
        value = (value or '').strip()
        new_no = value if field == 'version_no' else (t['version_no'] or '').strip()
        new_product = value if field == 'version_product' else (t['version_product'] or '').strip()
        if not new_no:
            value = ''
            version_extra = {'version_product': '', 'version_mode': 'none'}
        else:
            verr = _check_version_ref(new_no, new_product)
            if verr:
                return jsonify({'ok': False, 'msg': verr}), 400
            version_extra = {'version_mode': 'explicit'}
    if field == 'progress':
        try:
            if isinstance(value, bool):
                raise ValueError
            num = float(value)
            if num < 0 or num > 100:
                raise ValueError
            value = int(round(num))
        except (TypeError, ValueError):
            return jsonify({'ok': False, 'msg': '进度必须是 0–100 的整数，未保存'}), 400
    if field == 'status' and value not in ('未开始', '进行中', '已完成', '阻塞', '已取消'):
        return jsonify({'ok': False, 'msg': '任务状态不合法，未保存'}), 400
    if field in ('plan_start', 'plan_end'):
        value = _fmt_date(value)
        if value is None:
            return jsonify({'ok': False, 'msg': '日期格式无法识别，支持 2026-11-05 / 2026/11/05 / 2026.11.05 / 2026年11月5日'}), 400
    # v17.10.0.3：任务改「已完成」要项目负责人 / 管理员审批。
    # 项目负责人和管理员免审（自己审自己没有意义）；其余人提交后先落「完成申请」：
    # 状态保持进行中、进度封顶 95，等负责人批。
    if (field == 'status' and str(value).strip() == '已完成') \
            or (field == 'progress' and int(value) >= 100):
        if not (admin or project_owner):
            kids = db.execute(
                "SELECT COUNT(*) AS c FROM wbs_tasks WHERE parent_id=? AND COALESCE(status,'') NOT IN ('已完成','已取消')",
                (tid,)).fetchone()
            if kids and kids['c']:
                return jsonify({'ok': False,
                                'msg': '还有 %d 个子任务未完成，不能提交完成申请' % kids['c']}), 400
            me2 = session.get('username', '')
            now2 = datetime.now().strftime('%Y-%m-%d %H:%M')
            notes = []
            try:
                notes = json.loads(t['notes']) if t['notes'] else []
            except Exception:
                notes = []
            notes.append({'date': now2, 'author': me2,
                          'content': '提交完成申请，等待项目负责人审批（进度先按 95% 记）'})
            db.execute("UPDATE wbs_tasks SET status='进行中', progress=95, done_req='待审批', "
                       "done_req_by=?, done_req_at=?, done_req_note='', notes=? WHERE id=?",
                       (me2, now2, json.dumps(notes, ensure_ascii=False), tid))
            log_operation('WBS', '提交完成申请',
                          '任务#%d「%s」提交完成申请，等待项目负责人审批' % (tid, t['name']),
                          me2, project_id=t['project_id'], task_id=tid, db=db)
            db.commit()
            resp = {'ok': True, 'pending': True, 'value': '进行中',
                    'msg': '已提交完成申请：进度先记 95%，项目负责人审批通过后才变「已完成」。',
                    'linked': {'status': '进行中', 'progress': 95}, 'done_req': '待审批'}
            chain = _ancestor_chain(db, t['project_id'], tid)
            if chain:
                resp['ancestors'] = chain
                resp['parent'] = chain[0]
            return jsonify(resp)
    # v13.0.0.13：行内改负责人也做账号规范化（手输人名自动转 username，未匹配保留原文）
    if field == 'owner':
        value = _to_username(value)
    # v12.7.10.22 修复：行内保存 WBS 编号必须做同项目唯一校验，否则会出现两行同编号、层级挂接歧义
    code_updates = []
    if field == 'wbs_code':
        value = _wbs_code_normalize(value)
        if not value:
            return jsonify({'ok': False, 'msg': 'WBS 编号不能为空'}), 400
        old_code = (t['wbs_code'] or '').strip()
        if value != old_code:
            verr = _check_code_change(db, t['project_id'], tid, old_code, value)
            if verr:
                return jsonify({'ok': False, 'msg': verr}), 400
            dup = db.execute('SELECT id, name FROM wbs_tasks WHERE project_id=? AND wbs_code=? AND id!=?',
                             (t['project_id'], value, tid)).fetchone()
            if dup:
                return jsonify({'ok': False,
                                'msg': f'WBS编号「{value}」已被任务「{dup["name"]}」占用，请换一个编号'}), 400
            code_updates, err = _renumber_subtree(db, t['project_id'], tid, old_code, value)
            if err:
                return jsonify({'ok': False, 'msg': err}), 400
    old_value = t[field]
    # v13.0.0.29：状态与进度双向联动，避免出现「未开始 30%」「已完成 60%」这类自相矛盾的行
    extra = {}
    extra.update(version_extra)
    if field in ('plan_start', 'plan_end'):
        # v17.8.25.0：人工改过日期后，这条任务的窗口就不再当作“系统推导”，
        # 后续父任务调整只扩不收，不能把用户排的时间改窄
        extra['dates_auto'] = 0
    if field == 'progress':
        v = int(value)
        cur_st = (t['status'] or '未开始')
        if cur_st == '已取消':
            extra['status'] = '已取消'
        elif v >= 100:
            extra['status'] = '已完成'
        elif v <= 0:
            # 进度拖回 0：已完成/进行中都要退回未开始，不能留「已完成 0%」
            extra['status'] = '阻塞' if cur_st == '阻塞' else '未开始'
        else:
            # 进度拖回中间值：已完成必须降为进行中，不能留「已完成 55%」
            extra['status'] = '阻塞' if cur_st == '阻塞' else '进行中'
        # 统一收敛，防止「已取消」等特殊状态被上面的规则误改
        nst, npg = _normalize_task_state(extra.get('status', cur_st), v)
        extra['status'], value = nst, npg
    elif field == 'status':
        cur_pg = int(t['progress'] or 0)
        if value == '已完成':
            extra['progress'] = 100
        elif value == '未开始':
            extra['progress'] = 0
        elif value == '进行中' and cur_pg >= 100:
            # 从已完成改回进行中，进度不能仍是 100
            extra['progress'] = 99
        nst, npg = _normalize_task_state(value, extra.get('progress', cur_pg))
        value, extra['progress'] = nst, npg
    # v17.10.0.3：状态/进度被人为改动后，之前的完成申请一律作废（避免“已完成还挂着待审批”）
    if field in ('status', 'progress'):
        extra['done_req'] = ''
    sets = ', '.join(['%s=?' % k for k in extra.keys()] + ['%s=?' % field])
    db.execute('UPDATE wbs_tasks SET %s WHERE id=?' % sets,
               tuple(list(extra.values()) + [value, tid]))
    disp = {'progress': lambda v: f'{v}%'}.get(field, lambda v: v)
    # 复用同一份操作日志：带 project_id，项目页即可按项目查看；与业务写入同事务。
    log_operation('WBS', '行内编辑',
                  f'任务#{tid}「{t["name"]}」{_WBS_FIELD_LABELS.get(field, field)}：{disp(old_value)} → {disp(value)}',
                  session.get('username', ''), project_id=t['project_id'], task_id=tid, db=db)
    # 行内改了状态/进度后，本条任务自身也必须与最终口径一致；
    # 前面的 extra 已经算好，这里只兜底处理“字段以外的隐藏矛盾”。
    old_parent = t['parent_id'] or 0
    new_parent = old_parent
    subtree_moved = 0
    if field == 'wbs_code' and code_updates:
        # 先迁移后代（从深到浅或顺序无关，ID 不变），最后落自身编号；
        # 整个过程沿用同一连接，任一校验失败时已在上方整体拒绝。
        for new_code, row_id in code_updates:
            if row_id == tid:
                continue
            db.execute('UPDATE wbs_tasks SET wbs_code=? WHERE id=?', (new_code, row_id))
        subtree_moved = len(code_updates) - 1
        new_parent = _resolve_parent_by_code(db, t['project_id'], value, exclude_id=tid)
        db.execute('UPDATE wbs_tasks SET parent_id=? WHERE id=?', (new_parent, tid))
    db.commit()
    _sync_project_status(db, t['project_id'])
    if field == 'wbs_code' and code_updates:
        # 旧父任务掉了一个子任务、新父任务多了一个，两边都按剩余子任务重算状态与时间窗口
        # v17.8.25.0：时间改按现存子任务包络重算（旧父任务不能一直挂着搬走的子任务的时间）
        for pid in (old_parent, new_parent):
            if pid:
                _rollup_by_parent(db, pid)
        _refresh_dates_up(db, new_parent)   # 新父任务按包络纳入搬入的子任务
        _refresh_dates_up(db, old_parent)   # 旧父任务按剩余子任务收窄
        # 子树整体迁移后再对账一次：确认没有任务因编号变化而错挂
        if _reconcile_task_links(db, t['project_id']):
            db.commit()
    if field in ('plan_start', 'plan_end'):
        _sync_parent_dates(db, tid)
    if field in ('status', 'progress'):
        # v13.0.0.29：状态或进度任何一边变了，父任务都按事实重新汇总（可升可降）
        _rollup_parent_status(db, tid)
    # v13.0.0.13：负责人回传显示名，页面即时切换为"余丽莎"而非账号
    resp = {'ok': True, 'value': value,
            'disp': (_resolve_display(value) if field in ('owner', 'collaborators') else value)}
    # v17.9.40.0：工作内容 / 交付物标准 / 备注支持贴图，tokens 由前端按 [图N] 顺序回传
    if field in ('work_content', 'deliverable', 'remark'):
        toks = data.get('tokens')
        try:
            import paste_images as _paste
            if toks is not None:
                _paste.bind('wbs', tid, field, [x for x in (toks or []) if isinstance(x, str)])
            resp['disp_html'] = str(_paste.render(value, _paste.tokens_for('wbs', tid, field)))
        except Exception:
            pass
    if field == 'wbs_code' and code_updates:
        resp['reload'] = True
        resp['moved'] = subtree_moved
    # v13.0.0.29：状态/进度联动结果一并回给前端，行内控件即时对齐
    if extra:
        resp['linked'] = dict(extra)
    # v17.8.25.0：把整条祖先链回给前端。三层以上只刷直接父任务时，
    # 祖父那一行还停在旧值，用户会以为“没同步”。
    chain = _ancestor_chain(db, t['project_id'], tid)
    if chain:
        resp['ancestors'] = chain
        resp['parent'] = chain[0]
    return jsonify(resp)


def _normalize_task_state(status, progress):
    """把单条任务的状态/进度收敛到同一种事实口径。

    规则（以进度为事实源，状态跟着走；已完成但进度空白的按已完成处理）：
      · 已完成 + 0%        → 保留已完成，进度补 100（历史/导入常见“状态完成但没填进度”）
      · 已完成 + 1~99%     → 降为进行中，保留进度（用户把完成任务的进度拖回去时，状态不能卡在已完成）
      · 进行中 + 100%      → 已完成 100
      · 进行中 + 0%        → 未开始 0
      · 未开始 + >0        → 进行中（保留进度）
      · 阻塞               → 保留阻塞，进度按 0~100 夹取
      · 已取消             → 不参与父任务汇总，保留原进度
    父任务的状态/进度另由 _rollup_target 按直接子任务汇总，不在这里推导。
    """
    st = (status or '未开始').strip()
    if st not in ('未开始', '进行中', '已完成', '阻塞', '已取消'):
        st = '未开始'
    try:
        pg = max(0, min(100, int(float(progress or 0))))
    except Exception:
        pg = 0
    if st == '已取消':
        return st, pg
    if st == '未开始':
        if pg >= 100:
            return '已完成', 100
        if pg > 0:
            return '进行中', pg
        return '未开始', 0
    if st == '已完成':
        if pg <= 0:
            return '已完成', 100
        if pg < 100:
            return '进行中', pg
        return '已完成', 100
    if st == '进行中':
        if pg >= 100:
            return '已完成', 100
        if pg <= 0:
            return '未开始', 0
        return '进行中', pg
    # 阻塞：进度可以停在任意值，100% 也可能是“做完了但外部卡住”
    return '阻塞', pg


def _rollup_target(kids):
    """v13.0.0.29：由直接子任务推算父任务的（状态, 进度）。
    规则（全量推导，可升可降，不再"只升不降"）：
      · 全部子任务已完成        → 父 已完成，进度 100
      · 有子任务阻塞            → 父 阻塞，进度取均值
      · 全部子任务未开始        → 父 未开始，进度取均值
      · 其余（有做有没做）      → 父 进行中，进度取均值
    已取消的子任务不参与推导；子任务全是已取消时父也不动。"""
    live = [k for k in kids if (k['status'] or '未开始') != '已取消']
    if not live:
        return None, None
    sts = [(k['status'] or '未开始') for k in live]
    prs = []
    for k in live:
        try:
            prs.append(max(0, min(100, int(k['progress'] or 0))))
        except Exception:
            prs.append(0)
    if all(x == '已完成' for x in sts):
        st = '已完成'
    elif any(x == '阻塞' for x in sts):
        st = '阻塞'
    elif all(x == '未开始' for x in sts):
        st = '未开始'
    else:
        st = '进行中'
    prog = 100 if st == '已完成' else int(sum(prs) / len(prs) + 0.5)  # 四舍五入取整（round() 会把 82.5 抹成 82）
    return st, prog


def _rollup_by_parent(db, parent_id, quiet=False, _chain=None, depth=0):
    """按直接子任务重算父任务的状态与进度，并逐级向上。
    v13.0.0.22 初版只做了状态、且"只升不降"；v13.0.0.29 补齐：
      1) 状态可降（子任务从全部完成退回未开始/进行中，父任务跟着退，不再卡在已完成）；
      2) 父任务进度 = 直接子任务进度均值，父状态与进度不再各说各话；
      3) 可升可降意味着页面加载时做一次对账即可自愈历史脏数据。
    v17.8.25.0：加链路上环检测与深度上限（12 层），脏数据里 2.3 与 2.3.1
    互为父子时不会再把请求递归到爆栈。"""
    try:
        parent_id = int(parent_id or 0)
        if not parent_id or depth > 12:
            return
        _chain = set() if _chain is None else _chain
        if parent_id in _chain:
            return
        _chain.add(parent_id)
        kids = db.execute('SELECT status, progress FROM wbs_tasks WHERE parent_id=?', (parent_id,)).fetchall()
        if not kids:
            return
        target, prog = _rollup_target(kids)
        if target is None:
            return
        p = db.execute('SELECT status, progress, name, parent_id FROM wbs_tasks WHERE id=?', (parent_id,)).fetchone()
        if not p:
            return
        cur_st = p['status'] or '未开始'
        cur_pg = int(p['progress'] or 0)
        if cur_st != target or cur_pg != prog:
            db.execute('UPDATE wbs_tasks SET status=?, progress=? WHERE id=?', (target, prog, parent_id))
            # v17.10.0.3：系统按子任务汇总出的「已完成」不走审批（人工声明才要审批），
            # 顺手清掉父任务上可能残留的完成申请，避免“已完成还挂着待审批”。
            if target == '已完成':
                db.execute("UPDATE wbs_tasks SET done_req='' WHERE id=? AND COALESCE(done_req,'')<>''",
                           (parent_id,))
            db.commit()
            if not quiet:
                log_operation('WBS', '父任务自动汇总',
                              f'父任务#{parent_id}「{p["name"]}」{cur_st}/{cur_pg}% → {target}/{prog}%（按子任务汇总）',
                              session.get('username', ''))
        if p['parent_id']:
            _rollup_by_parent(db, p['parent_id'], quiet=quiet, _chain=_chain, depth=depth + 1)
    except Exception as e:
        print('=== _rollup_by_parent ===', e)


def _reconcile_project_rollups(db, project_id):
    """进详情页时按子任务对账全部父任务（含阶段行、多层父任务）。
    一次性读全项目任务在内存里自底向上推导，只把与推导不一致的行批量写回；
    数据本来就一致时零写入，不产生日志。用于自愈历史遗留的"父任务卡在已完成"等不一致。"""
    try:
        rows = db.execute('SELECT id, parent_id, status, progress FROM wbs_tasks WHERE project_id=?',
                          (project_id,)).fetchall()
        if not rows:
            return
        cur = {}
        orig = {}
        kids_of = {}
        for r in rows:
            cur[r['id']] = [(r['status'] or '未开始'), int(r['progress'] or 0)]
            orig[r['id']] = (cur[r['id']][0], cur[r['id']][1])
            if r['parent_id']:
                kids_of.setdefault(r['parent_id'], []).append(r['id'])
        # 先纠正自相矛盾的任务行。统一走 _normalize_task_state：
        # 「已完成 55%」降为「进行中 55%」，不再把进度强行补成 100，
        # 否则用户把完成任务的进度拖回去后，刷新页面会被系统偷偷改回 100。
        for tid, (st, prog) in list(cur.items()):
            if st == '已取消':
                continue
            nst, npg = _normalize_task_state(st, prog)
            if (nst, npg) != (st, prog):
                cur[tid] = [nst, npg]
        changed = []
        # v17.8.25.0：向上推导层数由 6 提到 12，五层以上嵌套也能一次算到位
        for _ in range(12):
            dirty = False
            for pid, kid_ids in kids_of.items():
                kids = [{'status': cur[k][0], 'progress': cur[k][1]} for k in kid_ids if k in cur]
                st, prog = _rollup_target(kids)
                if st is None:
                    continue
                old = cur.get(pid)
                if old is None:
                    continue
                if old[0] != st or old[1] != prog:
                    cur[pid] = [st, prog]
                    dirty = True
            if not dirty:
                break
        for pid, (st, prog) in cur.items():
            if orig.get(pid) != (st, prog):
                changed.append((st, prog, pid))
        if changed:
            db.executemany('UPDATE wbs_tasks SET status=?, progress=? WHERE id=?', changed)
            db.commit()
            log_operation('WBS', '父任务自动汇总',
                          f'打开项目详情时按子任务对账，纠正 {len(changed)} 条父任务的状态/进度',
                          session.get('username', ''))
    except Exception as e:
        print('=== _reconcile_project_rollups ===', e)


def _rollup_parent_status(db, tid):
    """v13.0.0.22：某条任务状态变化后，重算它的所有上级。"""
    try:
        t = db.execute('SELECT parent_id FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
        if t and t['parent_id']:
            _rollup_by_parent(db, t['parent_id'])
    except Exception:
        pass


def _refresh_dates_up(db, node_id, _depth=0):
    """从某条任务开始，按"现存子任务包络"重算它自己的时间窗口，再逐级向上。
    v17.8.25.0：任务被搬走 / 删除后，旧父任务要用这个收窄窗口；
    _sync_parent_dates 只能从「子任务」往上算，够不到已经没有这个子任务的旧父任务。
    dates_auto=1（窗口是系统按子任务算出来的）才收窄；人工填的窗口只扩不收。"""
    if not node_id or _depth > 12:
        return
    node = db.execute('SELECT parent_id, plan_start, plan_end, dates_auto FROM wbs_tasks WHERE id=?',
                      (node_id,)).fetchone()
    if not node:
        return
    kids = db.execute('''SELECT MIN(plan_start) AS ms, MAX(plan_end) AS me FROM wbs_tasks
                         WHERE parent_id=? AND plan_start!='' AND plan_end!='' ''',
                      (node_id,)).fetchone()
    auto = int(node['dates_auto'] or 0) == 1
    if kids and kids['ms']:
        if auto:
            new_ms, new_me = kids['ms'], kids['me']
        else:
            new_ms = min([x for x in (node['plan_start'] or '', kids['ms']) if x])
            new_me = max([x for x in (node['plan_end'] or '', kids['me']) if x])
        if (new_ms, new_me) != (node['plan_start'], node['plan_end']):
            db.execute('UPDATE wbs_tasks SET plan_start=?, plan_end=?, dates_auto=? WHERE id=?',
                       (new_ms, new_me, 1 if auto else 0, node_id))
            db.commit()
    if node['parent_id'] and node['parent_id'] != node_id:
        _refresh_dates_up(db, node['parent_id'], _depth=_depth + 1)


def _sync_parent_dates(db, child_id, _depth=0):
    """子任务时间变更后，把父任务时间扩展到覆盖「父任务 + 所有直接子任务」的时间并集。
    父任务 dates_auto=1（窗口本就由子任务推导）时直接取子任务包络，可扩可收；
    dates_auto=0（人工排的窗口）时只做并集扩张，绝不改窄用户填的时间。
    另加深度上限与自环保护，避免脏数据的父子环把递归打死。"""
    if _depth > 12:
        return
    child = db.execute('SELECT id, parent_id FROM wbs_tasks WHERE id=?', (child_id,)).fetchone()
    if not child or not child['parent_id'] or child['parent_id'] == child_id:
        return
    parent_id = child['parent_id']
    parent = db.execute('SELECT plan_start, plan_end, dates_auto FROM wbs_tasks WHERE id=?',
                        (parent_id,)).fetchone()
    if parent:
        kids = db.execute('''SELECT MIN(plan_start) AS ms, MAX(plan_end) AS me FROM wbs_tasks
                             WHERE parent_id=? AND plan_start!='' AND plan_end!='' ''',
                          (parent_id,)).fetchone()
        if kids and kids['ms']:
            if int(parent['dates_auto'] or 0) == 1:
                new_ms, new_me = kids['ms'], kids['me']
            else:
                new_ms = min([x for x in (parent['plan_start'] or '', kids['ms']) if x])
                new_me = max([x for x in (parent['plan_end'] or '', kids['me']) if x])
            if (new_ms, new_me) != (parent['plan_start'], parent['plan_end']):
                db.execute('UPDATE wbs_tasks SET plan_start=?, plan_end=? WHERE id=?',
                           (new_ms, new_me, parent_id))
                db.commit()
    _sync_parent_dates(db, parent_id, _depth=_depth + 1)


@blueprint.route('/wbs/<int:pid>/task/quickadd', methods=['POST'])
def wbs_task_quickadd(pid):
    """Excel风格快速新建：按WBS编号自动判断父子层级。
    v13.0.0.21：权限放开给项目负责人（owner）；参与人员仍只能通过导入 Excel 添加。
    管理员建的任务直接「已通过」；负责人建的任务进「待审批」，与导入 Excel 的规则一致。"""
    if not _wbs_is_project_owner(get_db(), pid):
        return jsonify({'ok': False, 'msg': '仅项目负责人、管理员可快速新建任务，其他成员可通过导入Excel添加'}), 403
    db = get_db()
    code = _wbs_code_normalize(request.form.get('wbs_code'))
    name = (request.form.get('name') or '').strip()
    if not code or not name:
        return jsonify({'ok': False, 'msg': 'WBS号和任务名必填'}), 400
    bad = _wbs_code_bad_reason(code)
    if bad:
        return jsonify({'ok': False, 'msg': bad}), 400
    dup = db.execute('SELECT id, name FROM wbs_tasks WHERE project_id=? AND wbs_code=?',
                     (pid, code)).fetchone()
    if dup:
        return jsonify({'ok': False, 'msg': f'WBS编号「{code}」已存在（任务：{dup["name"]}），请修改编号'}), 400
    parent_id = 0
    if '.' in code:
        parent_code = code.rsplit('.', 1)[0]
        parent = db.execute('SELECT id FROM wbs_tasks WHERE project_id=? AND wbs_code=?',
                            (pid, parent_code)).fetchone()
        if parent:
            parent_id = parent['id']
        else:
            # v17.8.25.0：父编号不存在时不能默默建一条「带点号却挂在根级」的幽灵行
            return jsonify({'ok': False,
                            'msg': f'父编号「{parent_code}」不存在：请先建「{parent_code}」，'
                                   f'或把编号改成不带小数点的根级编号（如 3）'}), 400
    # v17.10.0.1：项目负责人新建任务不再进“待审批”。负责人本来就对项目内的结构、
    # 内容、执行全权负责，再加一道管理员点通过只是把工期往后拖；项目本身仍须已通过。
    if _wbs_is_admin():
        approval = '已通过'
    else:
        proj = db.execute('SELECT approval_status FROM wbs_projects WHERE id=?', (pid,)).fetchone()
        if not proj or proj['approval_status'] != '已通过':
            return jsonify({'ok': False, 'msg': '项目待审批通过后才能新增任务'}), 403
        approval = '已通过'
    task_type = (request.form.get('task_type') or '').strip()
    demand_no = (request.form.get('demand_no') or '').strip()
    version_no = (request.form.get('version_no') or '').strip()
    version_product = (request.form.get('version_product') or '').strip()
    version_mode = (request.form.get('version_mode') or '').strip()
    if version_mode not in ('demand', 'explicit', 'none'):
        version_mode = 'explicit' if version_no else ('demand' if demand_no else 'none')
    if version_mode == 'explicit':
        if not version_no:
            version_mode = 'demand' if demand_no else 'none'
        else:
            verr = _check_version_ref(version_no, version_product)
            if verr:
                return jsonify({'ok': False, 'msg': verr}), 400
    else:
        version_no, version_product = '', ''
    db.execute('''INSERT INTO wbs_tasks
        (project_id, wbs_code, parent_id, name, work_content, owner, collaborators,
         plan_start, plan_end, deliverable, status, progress, approval_status, remark,
         version_no, version_product, version_mode, task_type, demand_no, dates_auto)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (pid, code, parent_id, name,
         request.form.get('work_content',''), _to_username(request.form.get('owner','')),
         _collab_text(request.form.get('collaborators','')), request.form.get('plan_start',''),
         request.form.get('plan_end',''), request.form.get('deliverable',''),
         '未开始', 0, approval, request.form.get('remark',''),
         version_no, version_product, version_mode, task_type, demand_no,
         0 if (request.form.get('plan_start','') or request.form.get('plan_end','')) else 1))
    new_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    db.commit()
    # v16.0.8.2：先建 2.6、后建 2 时，自动把 2.6 挂到新建的 2 下面
    if _reconcile_task_links(db, pid):
        db.commit()
    _sync_parent_dates(db, new_id)
    db.commit()
    log_operation('WBS', '快速新建',
                  f'P{pid} 快速新建任务 WBS#{code}「{name}」(tid={new_id}，'
                  f'{"直接生效" if approval == "已通过" else "待审批"})',
                  session.get('username', ''), project_id=pid, task_id=new_id)
    # v13.0.0.19：返回新任务 id，前端新建成功后直接跳转并高亮该行
    return jsonify({'ok': True, 'tid': new_id, 'pending': (approval == '待审批')})


@blueprint.route('/wbs/project/<int:pid>/tasks/approve', methods=['POST'])
def wbs_project_tasks_approve(pid):
    """管理员批量审批整个项目下所有待审批任务"""
    if session.get('user_role') not in ('admin', 'platform_admin'):
        return jsonify({'ok': False, 'msg': '无权限'}), 403
    db = get_db()
    action = (request.form.get('action') or '').strip()
    if action not in ('approve', 'reject'):
        return jsonify({'ok': False, 'msg': '审批动作无效：必须传 action=approve 或 action=reject'}), 400
    status = '已通过' if action == 'approve' else '已驳回'
    cur = db.execute('UPDATE wbs_tasks SET approval_status=? WHERE project_id=? AND approval_status=?',
                     (status, pid, '待审批'))
    db.commit()
    return jsonify({'ok': True, 'count': cur.rowcount})


@blueprint.route('/wbs/project/<int:pid>/tasks/resubmit', methods=['POST'])
def wbs_project_tasks_resubmit(pid):
    """普通用户：任务被驳回后，一键重新提交本项目下所有已驳回任务，进入待审批"""
    if session.get('user_role') in ('admin', 'platform_admin'):
        return jsonify({'ok': False, 'msg': '管理员无需重新提交'}), 400
    db = get_db()
    if not _wbs_is_project_owner(db, pid):
        return jsonify({'ok': False, 'msg': '只有项目负责人可以重新提交本项目的任务'}), 403
    cur = db.execute("UPDATE wbs_tasks SET approval_status='待审批' WHERE project_id=? AND approval_status='已驳回'",
                     (pid,))
    db.commit()
    return jsonify({'ok': True, 'count': cur.rowcount})


@blueprint.route('/wbs/task/<int:tid>/done_review', methods=['POST'])
def wbs_task_done_review(tid):
    """v17.10.0.3：审批任务的完成申请。只有项目负责人或系统管理员可操作。

    action=approve → 状态置「已完成」、进度 100，按既有规则汇总父任务、同步项目状态；
    action=reject  → 保持「进行中」/95%，标「已驳回」，必须写原因。
    """
    db = get_db()
    t = db.execute('SELECT * FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
    if not t:
        return jsonify({'ok': False, 'msg': '任务不存在'}), 404
    if not (_wbs_is_admin() or _wbs_is_project_owner(db, t['project_id'])):
        return jsonify({'ok': False, 'msg': '只有项目负责人或系统管理员可以审批完成申请'}), 403
    if (t['done_req'] or '') != '待审批':
        return jsonify({'ok': False, 'msg': '这条任务没有待审批的完成申请'}), 400
    data = request.get_json(silent=True) or {}
    action = (data.get('action') or '').strip()
    note = (data.get('note') or '').strip()
    me = session.get('username', '')
    now = datetime.now().strftime('%Y-%m-%d %H:%M')
    notes = []
    try:
        notes = json.loads(t['notes']) if t['notes'] else []
    except Exception:
        notes = []
    if action == 'approve':
        kids = db.execute(
            "SELECT COUNT(*) AS c FROM wbs_tasks WHERE parent_id=? AND COALESCE(status,'') NOT IN ('已完成','已取消')",
            (tid,)).fetchone()
        if kids and kids['c']:
            return jsonify({'ok': False, 'msg': '还有 %d 个子任务未完成，不能通过完成审批' % kids['c']}), 400
        notes.append({'date': now, 'author': me,
                      'content': '完成审批通过（申请人 %s）%s' % (t['done_req_by'] or '—',
                                                              '：' + note if note else '')})
        db.execute("UPDATE wbs_tasks SET status='已完成', progress=100, done_req='', "
                   "done_ok_by=?, done_ok_at=?, notes=? WHERE id=?",
                   (me, now, json.dumps(notes, ensure_ascii=False), tid))
        log_operation('WBS', '完成审批通过',
                      '任务#%d「%s」完成审批通过（申请人 %s）' % (tid, t['name'], t['done_req_by'] or '—'),
                      me, project_id=t['project_id'], task_id=tid, db=db)
        db.commit()
        _rollup_parent_status(db, tid)
        _sync_project_status(db, t['project_id'])
        resp = {'ok': True, 'status': '已完成', 'progress': 100, 'done_req': ''}
        chain = _ancestor_chain(db, t['project_id'], tid)
        if chain:
            resp['ancestors'] = chain
        return jsonify(resp)
    if action == 'reject':
        if not note:
            return jsonify({'ok': False, 'msg': '驳回必须填写原因'}), 400
        notes.append({'date': now, 'author': me,
                      'content': '完成审批驳回：%s（请补充后重新提交）' % note})
        db.execute("UPDATE wbs_tasks SET status='进行中', progress=95, done_req='已驳回', "
                   "done_req_note=?, done_ok_by=?, done_ok_at=?, notes=? WHERE id=?",
                   (note, me, now, json.dumps(notes, ensure_ascii=False), tid))
        log_operation('WBS', '完成审批驳回',
                      '任务#%d「%s」完成申请被驳回：%s' % (tid, t['name'], note[:80]),
                      me, project_id=t['project_id'], task_id=tid, db=db)
        db.commit()
        _sync_project_status(db, t['project_id'])
        return jsonify({'ok': True, 'status': '进行中', 'progress': 95, 'done_req': '已驳回'})
    return jsonify({'ok': False, 'msg': '审批动作无效'}), 400


@blueprint.route('/wbs/task/<int:tid>/notes_data')
def wbs_task_notes_data(tid):
    import json
    db = get_db()
    t = db.execute('SELECT * FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
    if not t:
        return jsonify({'notes': [], 'approval_ok': False})
    try:
        notes = json.loads(t['notes']) if t['notes'] else []
    except Exception:
        notes = []
    perms = _wbs_task_perms(db, t)
    view_ok = (_wbs_is_project_member(db, t['project_id']) or perms['is_task_owner']
               or perms['is_collaborator'] or _wbs_is_admin())
    if not view_ok:
        p = db.execute('SELECT id, name, owner FROM wbs_projects WHERE id=?', (t['project_id'],)).fetchone()
        owner = (p['owner'] if p else '') or '项目负责人'
        return jsonify({'ok': False, 'msg': '这个任务的进展只对项目成员、任务负责人和协作人开放。'
                                            '请让「%s」把你加入项目或任务协作人后再刷新。' % owner,
                        'entry': url_for('wbs.wbs_project_detail', pid=t['project_id']) if p else '',
                        'entry_label': '打开所属项目'}), 403
    for n in notes:
        n['can_edit'] = (_wbs_is_admin() or perms['is_project_owner']
                         or _wbs_is_person(n.get('author')))
    approved = t['approval_status'] == '已通过'
    if not _wbs_is_admin():
        okp, _ = _wbs_project_approved(db, t['project_id'])
        approved = approved and okp
    # v17.10.0.3：进展是随时会变的实时数据，禁止浏览器缓存，避免“打开还是旧列表”
    resp = jsonify({'notes': notes, 'approval_ok': approved})
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate'
    resp.headers['Pragma'] = 'no-cache'
    return resp


@blueprint.route('/wbs/task/<int:tid>/note', methods=['POST'])
def wbs_task_add_note(tid):
    """追加进展流水，不覆盖历史。管理员、项目负责人、任务负责人、任务协作人可添加（项目和任务均需审批通过）。

    v17.10.0.3：进展是「读整段 notes JSON → 追加 → 整字段覆盖写」。
    多进程 waitress 下两次提交会互相覆盖（实测 10 个并发只落 2 条，且全部返回成功），
    表现为“提交了却看不到”。这里放进 BEGIN IMMEDIATE 写事务里串行，数据库忙时短退避重试。
    """
    data = request.get_json(silent=True) or {}
    raw_content = data.get('content')
    # v17.10.0.4：content 传对象/数字时原来直接 .strip() 抛 AttributeError（500）。
    # 非法类型按空内容处理，统一回 400，避免把 500 暴露给用户。
    if raw_content is not None and not isinstance(raw_content, str):
        return jsonify({'ok': False, 'msg': '内容格式不正确'}), 400
    content = (raw_content or '').strip()
    if not content:
        return jsonify({'ok': False, 'msg': '内容为空'}), 400
    if len(content) > MAX_NOTE_CHARS:
        return jsonify({'ok': False,
                        'msg': '单条进展最多 %d 字（当前 %d 字）。内容太长会把任务页撑大、拖慢所有人，'
                               '请拆成多条登记，或把长材料放附件' % (MAX_NOTE_CHARS, len(content))}), 400
    db = get_db()
    for attempt in range(3):
        try:
            db.execute('BEGIN IMMEDIATE')
            t = db.execute('SELECT * FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
            if not t:
                db.rollback()
                return jsonify({'ok': False, 'msg': '任务不存在'}), 404
            if t['approval_status'] != '已通过':
                db.rollback()
                return jsonify({'ok': False, 'msg': '任务审批通过后才能添加进展'}), 403
            perms = _wbs_task_perms(db, t)
            if not perms['note']:
                db.rollback()
                return jsonify({'ok': False,
                                'msg': '只有项目负责人、任务负责人、任务协作人或管理员可登记进展'}), 403
            if not _wbs_is_admin():
                okp, msgp = _wbs_project_approved(db, t['project_id'])
                if not okp:
                    db.rollback()
                    return jsonify({'ok': False, 'msg': msgp}), 403
            notes = []
            try:
                notes = json.loads(t['notes']) if t['notes'] else []
            except Exception:
                notes = []
            me = session.get('username', '未登录')
            notes.append({
                'date': datetime.now().strftime('%Y-%m-%d %H:%M'),
                'author': me,
                'content': content,
            })
            db.execute('UPDATE wbs_tasks SET notes=? WHERE id=?',
                       (json.dumps(notes, ensure_ascii=False), tid))
            # v17.10.0.3：登记进展也进同一份操作日志，项目「操作记录」和工作台「最近动态」能看到
            log_operation('WBS', '登记进展',
                          '任务#%d「%s」登记进展：%s' % (tid, t['name'], content[:80]),
                          me, project_id=t['project_id'], task_id=tid, db=db)
            db.commit()
            return jsonify({'ok': True, 'count': len(notes), 'last': notes[-1]})
        except sqlite3.OperationalError as ex:
            try:
                db.rollback()
            except Exception:
                pass
            if 'locked' in str(ex).lower() and attempt < 2:
                time.sleep(0.08 * (attempt + 1))
                continue
            return jsonify({'ok': False, 'msg': '系统繁忙，请稍后重试（进展未保存）'}), 503
    return jsonify({'ok': False, 'msg': '系统繁忙，请稍后重试（进展未保存）'}), 503


@blueprint.route('/wbs/task/<int:tid>/note/update', methods=['POST'])
def wbs_task_update_note(tid):
    """编辑已登记的进展流水（按索引更新内容，保留登记时间和作者）。任务审批通过后（管理员或参与人）才能编辑。"""
    import json
    db = get_db()
    t = db.execute('SELECT * FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
    if not t:
        return jsonify({'ok': False, 'msg': '任务不存在'}), 404
    if t['approval_status'] != '已通过':
        return jsonify({'ok': False, 'msg': '任务审批通过后才能编辑进展'}), 403
    perms = _wbs_task_perms(db, t)
    if not perms['note']:
        return jsonify({'ok': False, 'msg': '无权限编辑该任务进展'}), 403
    data = request.get_json(silent=True) or {}
    try:
        idx = int(data.get('index', -1))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'msg': '无效的记录序号'}), 400
    raw_content = data.get('content')
    if raw_content is not None and not isinstance(raw_content, str):
        return jsonify({'ok': False, 'msg': '内容格式不正确'}), 400
    content = (raw_content or '').strip()
    if not content:
        return jsonify({'ok': False, 'msg': '内容为空'}), 400
    if len(content) > MAX_NOTE_CHARS:
        return jsonify({'ok': False, 'msg': '单条进展最多 %d 字（当前 %d 字）' % (MAX_NOTE_CHARS, len(content))}), 400
    notes = []
    try:
        notes = json.loads(t['notes']) if t['notes'] else []
    except Exception:
        notes = []
    if idx < 0 or idx >= len(notes):
        return jsonify({'ok': False, 'msg': '记录不存在'}), 404
    old = notes[idx]
    if not _wbs_is_admin() and not perms['is_project_owner'] and not _wbs_is_person(old.get('author')):
        return jsonify({'ok': False, 'msg': '只能编辑自己登记的进展；他人的进展由项目负责人或管理员修改'}), 403
    notes[idx] = {'date': old.get('date', ''), 'author': old.get('author', ''), 'content': content}
    db.execute('UPDATE wbs_tasks SET notes=? WHERE id=?', (json.dumps(notes, ensure_ascii=False), tid))
    db.commit()
    log_operation('WBS', '编辑进展', f'任务#{tid} 第{idx + 1}条进展已更新',
                  session.get('username', ''), project_id=t['project_id'], task_id=tid)
    return jsonify({'ok': True, 'count': len(notes), 'updated': notes[idx]})


@blueprint.route('/wbs/<int:pid>/snapshot/<path:fname>')
def wbs_snapshot_download(pid, fname):
    """v13.0.0.21：下载导入前自动生成的计划快照"""
    db = get_db()
    if not _wbs_is_project_owner(db, pid):
        flash('只有项目负责人或管理员可以下载计划快照', 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    safe = os.path.basename(fname)
    if not safe.lower().endswith('.xlsx') or not os.path.isfile(os.path.join(_snapshot_dir(), safe)):
        flash('快照文件不存在或已被清理（同一项目只保留最近 20 份）', 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=pid))
    return send_from_directory(_snapshot_dir(), safe, as_attachment=True)


@blueprint.route('/wbs/task/<int:tid>/upload', methods=['POST'])
def wbs_task_upload(tid):
    """上传产出物文件，追加到 attachment_path（多个用分号分隔）。管理员、项目负责人、任务负责人、任务协作人可上传（项目和任务均需审批通过）。"""
    db = get_db()
    t = db.execute('SELECT * FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
    if not t:
        return jsonify({'ok': False, 'msg': '任务不存在'}), 404
    if t['approval_status'] != '已通过':
        return jsonify({'ok': False, 'msg': '任务审批通过后才能上传产出物'}), 403
    perms = _wbs_task_perms(db, t)
    if not perms['attach']:
        return jsonify({'ok': False, 'msg': '只有项目负责人、任务负责人、任务协作人或管理员可上传产出物'}), 403
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'ok': False, 'msg': '未收到文件'}), 400
    # 单文件大小校验（multipart 下 file.content_length 不可靠，用请求体总大小近似）
    req_len = request.content_length or 0
    if req_len > MAX_UPLOAD_BYTES + 2048:
        return jsonify({'ok': False, 'msg': f'文件超过 50MB 上限（约 {req_len // 1024 // 1024}MB），请压缩后再上传'}), 413
    # 单任务附件数校验
    existing = [x for x in (t['attachment_path'] or '').split(';') if x]
    if len(existing) >= MAX_TASK_ATTACHMENTS:
        return jsonify({'ok': False, 'msg': f'单任务最多上传 {MAX_TASK_ATTACHMENTS} 个附件，请先删除不需要的'}), 413
    attach = _save_upload(f, 'wbs')
    if not attach:
        return jsonify({'ok': False, 'msg': '未收到文件'}), 400
    # v17.10.0.4：附件列表是「读整串 → 追加 → 整串覆盖写」，多人同时传会互相覆盖，
    # 实测 10 个并发只登记了 4 条（文件在磁盘上，但页面上看不到）。改成写事务 + 事务内重读。
    for _attempt in range(3):
        try:
            db.execute('BEGIN IMMEDIATE')
            cur = db.execute('SELECT attachment_path FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
            cur_files = [x for x in ((cur['attachment_path'] if cur else '') or '').split(';') if x]
            if len(cur_files) >= MAX_TASK_ATTACHMENTS:
                db.rollback()
                return jsonify({'ok': False, 'msg': f'单任务最多上传 {MAX_TASK_ATTACHMENTS} 个附件，请先删除不需要的'}), 413
            new_path = ';'.join(cur_files + [attach])
            db.execute('UPDATE wbs_tasks SET attachment_path=? WHERE id=?', (new_path, tid))
            db.commit()
            break
        except sqlite3.OperationalError:
            try:
                db.rollback()
            except Exception:
                pass
            time.sleep(0.15)
    else:
        try:
            os.remove(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads', attach))
        except OSError:
            pass
        return jsonify({'ok': False, 'msg': '数据库正忙，请稍后重试'}), 503
    fname = attach.split('/')[-1]
    log_operation('WBS', '上传附件', f'任务#{tid}「{t["name"]}」上传附件 {fname}',
                  session.get('username', ''), project_id=t['project_id'], task_id=tid)
    return jsonify({'ok': True, 'path': attach, 'name': fname})


@blueprint.route('/wbs/task/<int:tid>/del_attachment', methods=['POST'])
def wbs_task_del_attachment(tid):
    """删除指定产出物文件（应对传错文件后替换场景）。权限与上传一致。"""
    db = get_db()
    t = db.execute('SELECT * FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
    if not t:
        return jsonify({'ok': False, 'msg': '任务不存在'}), 404
    if t['approval_status'] != '已通过':
        return jsonify({'ok': False, 'msg': '任务审批通过后才能删除产出物'}), 403
    perms = _wbs_task_perms(db, t)
    if not perms['del_attach']:
        return jsonify({'ok': False, 'msg': '只有项目负责人、任务负责人或管理员可删除产出物'}), 403
    target = (request.form.get('filename') or '').strip()
    files = [f for f in (t['attachment_path'] or '').split(';') if f]
    if target not in files:
        return jsonify({'ok': False, 'msg': '产出物不存在或已被删除'}), 404
    # 物理删除文件（相对 uploads 目录），文件已不存在也允许清理记录
    try:
        os.remove(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads', target))
    except OSError:
        pass
    files.remove(target)
    db.execute('UPDATE wbs_tasks SET attachment_path=? WHERE id=?', (';'.join(files), tid))
    db.commit()
    log_operation('WBS', '删除附件', f'任务#{tid}「{t["name"]}」删除附件 {target.split("/")[-1]}',
                  session.get('username', ''), project_id=t['project_id'], task_id=tid)
    return jsonify({'ok': True})


@blueprint.route('/wbs/template')
def wbs_template():
    """下载 Excel 导入模板（与截图同格式）"""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from io import BytesIO
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'WBS计划'
    headers = ['WBS编号','阶段/任务','工作内容','负责人','协作/支撑','计划开始(YYYY-MM-DD)','计划结束(YYYY-MM-DD)','交付物/判定标准','状态','进度','备注']
    header_fill = PatternFill('solid', fgColor='2B579A')
    header_font = Font(color='FFFFFF', bold=True, size=11)
    thin = Side(style='thin', color='D0D7E5')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for i, h in enumerate(headers, 1):
        c = ws.cell(row=1, column=i, value=h)
        c.fill = header_fill; c.font = header_font
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        c.border = border
    widths = [10, 22, 30, 10, 16, 12, 12, 22, 10, 8, 20]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    # v13.0.0.22（P0）：模板里的编号列也加批注，避免用户把改编号当成"改任务"
    try:
        from openpyxl.comments import Comment
        ws['A1'].comment = Comment(
            '编号列请勿修改：导入按编号匹配已有任务。要改编号，请在系统任务表格里对着编号单元格直接改，'
            '产出物和进展都会保留。', '业务系统', width=330, height=120)
    except Exception:
        pass
    # 示例行（含状态/进度；状态可选：未开始/进行中/已完成/阻塞，进度 0-100）
    samples = [
        [1, '阶段一·资源诉求（输入梳理）', '汇总各渠道输入，为问题定位提供基线', '', '', '2026-10-12', '2026-10-16', '', '进行中', 30, ''],
        ['1.1', '在轨测试情况', '统计切换性能的比对情况（切换失败率、切换时延）', '余丽莎', '谭富元、李雪', '2026-10-12', '2026-10-16', '数据统计表/比对报告', '已完成', 100, ''],
        ['1.2', '质量测试情况', '实验室入网性能/切换性能的测试结果收集', '袁谅', '', '2026-10-12', '2026-10-16', '测试结果记录', '未开始', 0, ''],
        [2, '阶段二·问题现象汇总分析', '整合阶段一输入，复现问题、定位根因', '', '', '2026-10-16', '2026-10-22', '', '未开始', 0, ''],
        ['2.1', '问题现象汇总分析', '汇总失败率偏高与切换时延偏长的现象', '余丽莎', '袁谅、谭富元', '2026-10-16', '2026-10-19', '问题现象汇总表', '未开始', 0, ''],
    ]
    for r, row in enumerate(samples, 2):
        for c, v in enumerate(row, 1):
            cell = ws.cell(row=r, column=c, value=v)
            cell.border = border
            cell.alignment = Alignment(vertical='center', wrap_text=True)
            if '.' not in str(row[0]):
                cell.fill = PatternFill('solid', fgColor='D6E4F5')
    # 日期格式说明批注（v12.7.6：时间格式容错提示）
    try:
        from openpyxl.comments import Comment
        for rr in range(2, 2 + len(samples)):
            c6 = ws.cell(row=rr, column=6)
            c7 = ws.cell(row=rr, column=7)
            note = Comment('日期支持：2026-11-05 / 2026/11/05 / 2026.11.05 / 2026年11月5日 / 20261105；'
                           '也支持 Excel 日期类型直接填写。', '业务高效运转系统', height=90, width=320)
            c6.comment = note
            c7.comment = note
    except Exception:
        pass
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return _send_bytes(buf.getvalue(), 'WBS_template.xlsx')


def _build_wbs_workbook(db, pid):
    """v13.0.0.21：导出与导入前快照共用同一套工作簿构建逻辑，保证快照可直接用于导入。"""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    p = db.execute('SELECT * FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not p:
        return None, ''
    tasks = db.execute('SELECT * FROM wbs_tasks WHERE project_id=?', (pid,)).fetchall()
    tasks = sorted(tasks, key=lambda t: (_natural_key(t['wbs_code'] or ''), t['id']))
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = 'WBS计划'
    # v12.7.10.12：补上页面有、导出缺的两列「进展」「产出物」。
    # 注意：导入是按列位置解析的（第9列必须是状态关键字），因此新列只能追加在最后。
    headers = ['WBS编号','阶段/任务','工作内容','负责人','协作/支撑','计划开始','计划结束','交付物/判定标准','状态','进度','备注','进展','产出物']
    header_fill = PatternFill('solid', fgColor='2B579A')
    thin = Side(style='thin', color='D0D7E5')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for i, h in enumerate(headers, 1):
        c = ws.cell(row=1, column=i, value=h)
        c.fill = header_fill; c.font = Font(color='FFFFFF', bold=True, size=11)
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True); c.border = border
    widths = [10, 22, 30, 10, 16, 12, 12, 22, 10, 8, 20, 42, 24]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    # v13.0.0.22（P0）：编号列加批注，提醒导入时按编号匹配、编号不能在这列改
    try:
        from openpyxl.comments import Comment
        ws['A1'].comment = Comment(
            '导入时系统按本列编号匹配任务：编号请勿修改（改编号 = 新增一条 + 老任务连同产出物留在原编号）。'
            '要调整编号，请在系统任务表格里对着编号单元格直接改。', '业务系统', width=340, height=130)
    except Exception:
        pass
    r = 2
    child_ids = {t['parent_id'] for t in tasks if t['parent_id']}
    for t in tasks:
        is_phase = t['id'] in child_ids
        notes_txt = _notes_export_text(t['notes'])
        vals = [t['wbs_code'], _xlsx_safe(t['name']), _xlsx_safe(t['work_content']), _xlsx_safe(t['owner'] or ''), _xlsx_safe(t['collaborators'] or ''),
                t['plan_start'] or '', t['plan_end'] or '', _xlsx_safe(t['deliverable'] or ''),
                t['status'] or '未开始', t['progress'] or 0, _xlsx_safe(t['remark'] or ''),
                _xlsx_safe(notes_txt), _xlsx_safe(_attach_export_text(t['attachment_path']))]
        for c, v in enumerate(vals, 1):
            cell = ws.cell(row=r, column=c, value=v)
            cell.border = border
            cell.alignment = Alignment(vertical='center', wrap_text=True)
            if is_phase:
                cell.fill = PatternFill('solid', fgColor='D6E4F5')
        n_lines = notes_txt.count('\n') + 1 if notes_txt else 1
        if n_lines > 1:
            ws.row_dimensions[r].height = min(15.0 * n_lines + 3, 160)
        r += 1
    return wb, (p['name'] or ('项目%d' % pid))


def _snapshot_dir():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads', 'snapshots')


def _save_import_snapshot(db, pid):
    """v13.0.0.21：导入前把当前计划落一份 xlsx 快照到服务器，返回文件名（失败返回空串）。
    同一个项目只保留最近 20 份。"""
    try:
        wb, pname = _build_wbs_workbook(db, pid)
        if wb is None:
            return ''
        from io import BytesIO
        buf = BytesIO(); wb.save(buf)
        d = _snapshot_dir(); os.makedirs(d, exist_ok=True)
        safe_name = ''.join(ch for ch in str(pname) if ch.isalnum() or ch in '._-（）')
        fname = 'WBS_%s_导入前快照_%s.xlsx' % (safe_name, datetime.now().strftime('%Y%m%d_%H%M%S'))
        with open(os.path.join(d, fname), 'wb') as fh:
            fh.write(buf.getvalue())
        prefix = 'WBS_%s_导入前快照_' % safe_name
        olds = sorted(f for f in os.listdir(d) if f.startswith(prefix) and f.endswith('.xlsx'))
        for f in olds[:-20]:
            try:
                os.remove(os.path.join(d, f))
            except OSError:
                pass
        return fname
    except Exception:
        return ''


@blueprint.route('/wbs/<int:pid>/export')
def wbs_export(pid):
    """导出当前项目WBS为Excel，含状态/进度列，与导入模板同格式。
    ?tag=preimport 时文件名标注「导入前快照」。"""
    db = get_db()
    wb, pname = _build_wbs_workbook(db, pid)
    if wb is None:
        return redirect(url_for('wbs.wbs_projects'))
    from io import BytesIO
    buf = BytesIO(); wb.save(buf); buf.seek(0)
    tag = (request.args.get('tag') or '').strip()
    if tag == 'preimport':
        fname = 'WBS_%s_导入前快照_%s.xlsx' % (pname, datetime.now().strftime('%Y%m%d_%H%M%S'))
    else:
        fname = 'WBS_%s.xlsx' % pname
    fname = fname.replace('/', '_')
    return _send_bytes(buf.getvalue(), fname)


def _notes_export_text(raw):
    """v12.7.10.12 把 wbs_tasks.notes（JSON 流水）合并成多行文本：时间 登记人：内容"""
    if not raw:
        return ''
    try:
        notes = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return ''
    if not isinstance(notes, list):
        return ''
    lines = []
    for n in notes:
        if not isinstance(n, dict):
            continue
        d = str(n.get('date') or '').strip()
        a = str(n.get('author') or '').strip()
        c = str(n.get('content') or '').replace('\r', '').strip()
        head = ' '.join(x for x in (d, a) if x)
        lines.append(f'{head}：{c}' if head else c)
    return '\n'.join(lines)


def _attach_export_text(raw):
    """v12.7.10.12 attachment_path（分号分隔，可能带目录）→ 只取文件名，用「、」连接"""
    if not raw:
        return ''
    out = []
    for x in str(raw).split(';'):
        x = x.strip()
        if not x:
            continue
        base = os.path.basename(x.replace('\\', '/'))
        out.append(base or x)
    return '、'.join(out)


def _xlsx_safe(v):
    """Excel 公式注入防御（CWE-1236）：以 = + - @ 开头的文本前置单引号强制按文本处理"""
    if isinstance(v, str) and v and v[0] in ('=', '+', '-', '@'):
        return "'" + v
    return v


def _send_bytes(content, filename):
    import tempfile
    from flask import send_file
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.xlsx')
    tmp.write(content); tmp.close()
    return send_file(tmp.name, as_attachment=True, download_name=filename,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ---------------------------------------------------------------- 全局搜索契约
def global_search(q, username):
    """WBS 项目/任务搜索；WBS 对全员只读，不额外按负责人过滤。"""
    from flask import url_for
    db = get_db()
    like = '%' + (q or '').strip() + '%'
    out = []
    try:
        for p in db.execute(
                'SELECT id,name,owner,status FROM wbs_projects '
                'WHERE name LIKE ? OR owner LIKE ? OR description LIKE ? '
                'ORDER BY id DESC LIMIT 6', (like, like, like)):
            out.append({'type': 'WBS 项目', 'title': p['name'] or ('项目 #%s' % p['id']),
                        'subtitle': '负责人：%s · %s' % (p['owner'] or '—', p['status'] or ''),
                        'url': '/wbs/%d' % p['id']})
    except Exception:
        pass
    try:
        for t in db.execute(
                'SELECT id,project_id,name,wbs_code,owner,status FROM wbs_tasks '
                'WHERE name LIKE ? OR wbs_code LIKE ? OR owner LIKE ? '
                'ORDER BY id DESC LIMIT 6', (like, like, like)):
            out.append({'type': 'WBS 任务',
                        'title': '%s %s' % (t['wbs_code'] or '', t['name'] or ''),
                        'subtitle': '负责人：%s · %s' % (t['owner'] or '—', t['status'] or ''),
                        'url': '/wbs/%d?task_highlight=%d' % (t['project_id'], t['id'])})
    except Exception:
        pass
    return out


# ------------------------------------------------------------------ 全平台待审批总览契约
def admin_approval_summary(db, username):
    """平台管理员看到的 WBS 待审批总量：项目 + 任务。

    只做统计和入口，不把 50 条明细塞进工作台；管理员点进 WBS 列表逐个处理。
    """
    try:
        p = db.execute("SELECT COUNT(*) c FROM wbs_projects WHERE approval_status='待审批'").fetchone()['c']
        t = db.execute("SELECT COUNT(*) c FROM wbs_tasks WHERE approval_status='待审批'").fetchone()['c']
    except Exception:
        p, t = 0, 0
    return [{
        'key': 'wbs_pending',
        'name': 'WBS 项目/任务审批',
        'count': int(p or 0) + int(t or 0),
        'url': '/wbs?approval=pending',
        'icon': '📊',
        'note': '项目 %d · 任务 %d' % (int(p or 0), int(t or 0)),
    }]
