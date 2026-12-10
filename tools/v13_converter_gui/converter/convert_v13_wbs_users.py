# -*- coding: utf-8 -*-
"""
把 V13.0.0.35 的 business.db 转成当前版本可用的“仅 WBS + 用户管理”库。

不是整库拷贝。脚本会：
  1. 用当前系统代码新建一个空白库（平台结构、插件登记、schema 版本都是新的）；
  2. 只从旧库导入 users / wbs_projects / wbs_tasks；
  3. 补齐新版本字段默认值，校验父子任务、WBS 编号、进度；
  4. 按 attachment_path 找到旧附件，复制到新目录并把路径改写成 wbs/<文件名>；
  5. 先在临时文件里完成，校验计数、外键、附件后再原子替换目标库；
  6. 输出 JSON 迁移报告，失败不破坏目标库。

用法（在系统的 app 目录下执行）：
  python ..\\scripts\\convert_v13_wbs_users.py ^
      --source D:\\旧包\\app\\business.db ^
      --target D:\\新包\\app\\business.db ^
      --attachments D:\\旧包\\app\\plugins\\wbs\\uploads ^
      --target-attachments D:\\新包\\app\\plugins\\wbs\\uploads

不带 --attachments 时，会自动在旧库同级查找：
  plugins/wbs/uploads、uploads、app/plugins/wbs/uploads
找不到附件会明确报错；确实有历史坏链时可加 --allow-missing-attachments。

也可以只预览：
  python scripts/convert_v13_wbs_users.py --source 旧.db --dry-run

独立图形工具不再要求选择新系统 app 目录，改用随工具附带的空白库模板：
  python converter/convert_v13_wbs_users.py ^
      --source 旧.db --target 输出\\business.db ^
      --template-db template/business_template.db ^
      --target-attachments 输出\\plugins\\wbs\\uploads
"""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unicodedata
from datetime import datetime
from urllib.parse import unquote, urlparse

# 允许从仓库根目录或 app 目录运行
HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(os.path.dirname(HERE), 'app')
if not os.path.isdir(APP_DIR):
    APP_DIR = os.path.abspath(os.path.join(os.getcwd(), 'app'))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

KEEP_TABLES = {'plugin_registry', 'plugin_tables', 'schema_version'}
USER_FIELDS = ['id', 'username', 'password', 'display_name', 'role',
               'is_active', 'created_at', 'deleted', 'department']
PROJECT_FIELDS = ['id', 'name', 'description', 'owner', 'start_date', 'end_date',
                  'status', 'created_at', 'updated_at', 'participants', 'approver',
                  'approval_status', 'project_type', 'created_by', 'product_code',
                  'version_no', 'build_id', 'version_product', 'group_tag']
TASK_FIELDS = ['id', 'project_id', 'wbs_code', 'parent_id', 'name', 'work_content',
               'owner', 'collaborators', 'plan_start', 'plan_end', 'deliverable',
               'status', 'progress', 'sort_order', 'priority', 'attachment_path',
               'participants', 'notes', 'approval_status', 'remark', 'version_no',
               'version_product', 'task_type', 'demand_no', 'version_mode', 'dates_auto']


def qident(name):
    return '"' + str(name).replace('"', '""') + '"'


def table_exists(con, name):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (name,)).fetchone())


def columns(con, name):
    return [r[1] for r in con.execute('PRAGMA table_info(%s)' % qident(name))]


def scalar(con, sql, params=()):
    row = con.execute(sql, params).fetchone()
    return row[0] if row else None


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def normalize_path(raw):
    """把旧库里的附件路径统一成可比较的相对路径。"""
    raw = unquote(str(raw or '')).replace('\\', '/').strip()
    while raw.startswith('./'):
        raw = raw[2:]
    raw = unicodedata.normalize('NFC', raw)
    if raw.startswith('uploads/'):
        raw = raw[len('uploads/'):]
    if raw.startswith('wbs_uploads/'):
        raw = 'wbs/' + raw[len('wbs_uploads/'):]
    return raw


def path_keys(raw):
    """生成附件匹配用的键：兼容 URL 编码、大小写、uploads/ 与 wbs/ 前缀。"""
    rel = normalize_path(raw)
    keys = {rel.casefold(), os.path.basename(rel).casefold()}
    if rel.startswith('uploads/'):
        keys.add(rel[len('uploads/'):].casefold())
    if rel.startswith('wbs/'):
        keys.add(rel[4:].casefold())
    if rel.startswith('wbs_uploads/'):
        keys.add(('wbs/' + rel[len('wbs_uploads/'):]).casefold())
    return {k for k in keys if k}


def build_attachment_index(roots):
    """给旧附件目录建索引，键包含相对路径和文件名。"""
    index = {}
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, _, filenames in os.walk(root):
            for fname in filenames:
                full = os.path.join(dirpath, fname)
                rel = os.path.relpath(full, root).replace('\\', '/')
                for key in {rel.casefold(), fname.casefold()}:
                    index.setdefault(key, []).append(full)
    return index


def find_attachment_candidates(raw, index):
    uniq = []
    for key in path_keys(raw):
        for full in index.get(key, []):
            if full not in uniq:
                uniq.append(full)
    return uniq


def attachment_preview(refs, roots):
    """只读核对附件：返回引用数、找到数、缺失清单、歧义清单。"""
    index = build_attachment_index(roots)
    result = {
        'total': len(refs), 'found': 0, 'external': 0, 'missing': 0,
        'ambiguous': 0, 'missing_items': [], 'ambiguous_items': [],
    }
    for task_id, raw in refs:
        if is_external(raw):
            result['external'] += 1
            continue
        candidates = find_attachment_candidates(raw, index)
        if not candidates:
            result['missing'] += 1
            if len(result['missing_items']) < 50:
                result['missing_items'].append({'task_id': task_id, 'path': raw})
            continue
        if len(candidates) > 1:
            try:
                hashes = {sha256_file(x) for x in candidates}
            except Exception:
                hashes = set()
            if len(hashes) > 1:
                result['ambiguous'] += 1
                if len(result['ambiguous_items']) < 20:
                    result['ambiguous_items'].append({'task_id': task_id, 'path': raw})
                continue
        result['found'] += 1
    return result


def is_external(raw):
    return str(raw or '').lower().startswith(('http://', 'https://'))


def candidate_attachment_roots(source_db):
    base = os.path.dirname(os.path.abspath(source_db))
    names = [
        os.path.join(base, 'plugins', 'wbs', 'uploads'),
        os.path.join(base, 'uploads'),
        os.path.join(base, 'wbs_uploads'),
        os.path.join(base, 'app', 'plugins', 'wbs', 'uploads'),
        os.path.join(base, 'app', 'uploads'),
        os.path.join(base, 'app', 'wbs_uploads'),
        os.path.join(os.path.dirname(base), 'plugins', 'wbs', 'uploads'),
    ]
    return [p for p in names if os.path.isdir(p)]


def validate_template_db(path):
    """校验随工具附带的空白模板：结构齐全，且用户/WBS 三张表为空。"""
    con = sqlite3.connect(path)
    try:
        con.execute('PRAGMA query_only = ON')
        required = {'users', 'wbs_projects', 'wbs_tasks'}
        have = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        missing = required - have
        if missing:
            raise RuntimeError('空白库模板缺少表：%s' % ', '.join(sorted(missing)))
        integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
        if integrity != 'ok':
            raise RuntimeError('空白库模板完整性校验失败：%s' % integrity)
        for table in ('users', 'wbs_projects', 'wbs_tasks'):
            if con.execute('SELECT COUNT(*) FROM %s' % qident(table)).fetchone()[0]:
                raise RuntimeError('空白库模板不是空的：%s 表有数据' % table)
    finally:
        con.close()


def build_blank_db(target, app_version='unknown'):
    """用当前系统代码建一个干净库，保留插件登记与 schema 版本。"""
    if APP_DIR not in sys.path:
        sys.path.insert(0, APP_DIR)
    os.chdir(APP_DIR)
    import app as app_module  # noqa: E402
    import plugin_system  # noqa: E402

    app_module.app.config['DATABASE'] = target
    with app_module.app.app_context():
        app_module.init_db()
        plugin_system.init_plugin_tables()

    con = sqlite3.connect(target)
    tables = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    for table in tables:
        if table in KEEP_TABLES:
            continue
        con.execute('DELETE FROM %s' % qident(table))
    if table_exists(con, 'sqlite_sequence'):
        con.execute("DELETE FROM sqlite_sequence WHERE name IN "
                    "('users','wbs_projects','wbs_tasks')")
    # 当前正式库里有一部分 WBS 字段是运行时 ALTER 出来的，干净库初始化不一定带上。
    # 转换器自己补齐，保证 WBS 页面能直接读。
    project_add = {
        'project_type': "TEXT DEFAULT ''",
        'created_by': "TEXT DEFAULT ''",
        'product_code': "TEXT DEFAULT ''",
        'build_id': "TEXT DEFAULT ''",
        'version_product': "TEXT DEFAULT ''",
        'group_tag': "TEXT DEFAULT ''",
    }
    task_add = {
        'version_no': "TEXT DEFAULT ''",
        'version_product': "TEXT DEFAULT ''",
        'task_type': "TEXT DEFAULT ''",
        'demand_no': "TEXT DEFAULT ''",
        'version_mode': "TEXT DEFAULT 'none'",
        'dates_auto': "INTEGER DEFAULT 0",
    }
    for table, adds in (('wbs_projects', project_add), ('wbs_tasks', task_add)):
        have = set(columns(con, table))
        for name, ddl in adds.items():
            if name not in have:
                con.execute('ALTER TABLE %s ADD COLUMN %s %s' % (qident(table), qident(name), ddl))
    con.commit()
    con.close()
    return app_version


def import_users(src, dst, report):
    """按账号去重导入。旧库没有的字段补默认值；明文密码留给系统启动时升级。"""
    cols = columns(src, 'users')
    if 'username' not in cols:
        raise RuntimeError('旧库 users 表缺少 username，无法导入')
    role_values = {}
    inserted = []
    rows = src.execute('SELECT * FROM users ORDER BY id').fetchall()
    src_cols = cols
    for row in rows:
        data = {c: row[i] for i, c in enumerate(src_cols)}
        username = str(data.get('username') or '').strip()
        if not username:
            report['warnings'].append('跳过用户名为空的用户记录 id=%s' % data.get('id'))
            continue
        role = str(data.get('role') or 'user').strip()
        if role == 'admin':
            role = 'platform_admin'
            role_values['admin'] = role_values.get('admin', 0) + 1
        if role not in ('platform_admin', 'admin', 'user'):
            report['warnings'].append('用户 %s 的角色 %r 不在当前字典，按 user 导入' % (username, role))
            role = 'user'
        vals = {
            'id': data.get('id'),
            'username': username,
            'password': data.get('password') or '',
            'display_name': data.get('display_name') or data.get('name') or username,
            'role': role,
            'is_active': 1 if str(data.get('is_active', 1)) not in ('0', 'False', 'false', '') else 0,
            'created_at': data.get('created_at') or datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'deleted': 1 if str(data.get('deleted') or 0) in ('1', 'True', 'true') else 0,
            'department': data.get('department') or None,
        }
        dst.execute(
            '''INSERT INTO users (id,username,password,display_name,role,is_active,
               created_at,deleted,department) VALUES (?,?,?,?,?,?,?,?,?)''',
            (vals['id'], vals['username'], vals['password'], vals['display_name'], vals['role'],
             vals['is_active'], vals['created_at'], vals['deleted'], vals['department']))
        inserted.append(vals['username'])
    report['counts']['users'] = len(inserted)
    report['users'] = inserted
    if role_values:
        report['role_mapping'] = role_values
    return inserted


def map_project(data):
    return {
        'name': data.get('name') or '未命名项目',
        'description': data.get('description') or '',
        'owner': data.get('owner') or '',
        'start_date': data.get('start_date') or '',
        'end_date': data.get('end_date') or '',
        'status': data.get('status') or '进行中',
        'created_at': data.get('created_at') or '',
        'updated_at': data.get('updated_at') or '',
        'participants': data.get('participants') or '',
        'approver': data.get('approver') or '',
        'approval_status': data.get('approval_status') or '已通过',
        'project_type': data.get('project_type') or '',
        'created_by': data.get('created_by') or data.get('owner') or '',
        'product_code': data.get('product_code') or '',
        'version_no': data.get('version_no') or '',
        'build_id': data.get('build_id') or '',
        'version_product': data.get('version_product') or data.get('product_code') or '',
        'group_tag': data.get('group_tag') or '',
    }


def map_task(data, old_to_new_project, report):
    old_pid = data.get('project_id')
    new_pid = old_to_new_project.get(old_pid)
    if new_pid is None:
        raise RuntimeError('任务 id=%s 指向不存在的项目 %r' % (data.get('id'), old_pid))
    progress = data.get('progress')
    try:
        progress = int(float(progress))
    except (TypeError, ValueError):
        progress = 0
    progress = max(0, min(100, progress))
    return {
        'project_id': new_pid,
        'wbs_code': str(data.get('wbs_code') or '').strip(),
        'parent_id': data.get('parent_id') or 0,
        'name': data.get('name') or '未命名任务',
        'work_content': data.get('work_content') or '',
        'owner': data.get('owner') or '',
        'collaborators': data.get('collaborators') or '',
        'plan_start': data.get('plan_start') or '',
        'plan_end': data.get('plan_end') or '',
        'deliverable': data.get('deliverable') or '',
        'status': data.get('status') or '未开始',
        'progress': progress,
        'sort_order': data.get('sort_order') or 0,
        'priority': data.get('priority') or 'P2中',
        'attachment_path': data.get('attachment_path') or '',
        'participants': data.get('participants') or '',
        'notes': data.get('notes') or '',
        'approval_status': data.get('approval_status') or '已通过',
        'remark': data.get('remark') or '',
        'version_no': data.get('version_no') or '',
        'version_product': data.get('version_product') or '',
        'task_type': data.get('task_type') or '',
        'demand_no': data.get('demand_no') or '',
        'version_mode': data.get('version_mode') or 'none',
        'dates_auto': 0,
    }


def validate_wbs(projects, tasks, report):
    project_ids = {p['id'] for p in projects}
    code_seen = {}
    for t in tasks:
        if t['project_id'] not in project_ids:
            raise RuntimeError('任务 id=%s 的项目 %s 不存在' % (t['id'], t['project_id']))
        key = (t['project_id'], t['wbs_code'])
        if t['wbs_code'] and key in code_seen:
            raise RuntimeError('项目 %s 内 WBS 编号重复：%s（任务 %s 与 %s）' % (
                t['project_id'], t['wbs_code'], code_seen[key], t['id']))
        code_seen[key] = t['id']
    task_ids = {t['id'] for t in tasks}
    task_project = {t['id']: t['project_id'] for t in tasks}
    for t in tasks:
        pid = t['parent_id']
        if pid in (None, 0, ''):
            t['parent_id'] = 0
        elif pid not in task_ids:
            report['warnings'].append('任务 %s 的父任务 %s 不存在，已置为根任务' % (t['id'], pid))
            t['parent_id'] = 0
        elif task_project[pid] != t['project_id']:
            report['warnings'].append('任务 %s 的父任务 %s 跨项目，已置为根任务' % (t['id'], pid))
            t['parent_id'] = 0
    # 防止父子环
    for t in tasks:
        seen = set()
        cur = t['id']
        while cur not in (0, None):
            if cur in seen:
                report['warnings'].append('任务 %s 的父链存在环，已断开父任务' % t['id'])
                t['parent_id'] = 0
                break
            seen.add(cur)
            cur = next((x['parent_id'] for x in tasks if x['id'] == cur), 0)


def collect_attachment_refs(tasks):
    refs = []
    for t in tasks:
        raw = t.get('attachment_path') or ''
        for item in str(raw).split(';'):
            item = item.strip()
            if item:
                refs.append((t['id'], item))
    return refs


def attachment_refs_from_db(con):
    refs = []
    for row in con.execute("SELECT id, attachment_path FROM wbs_tasks WHERE COALESCE(attachment_path,'')<>'' ORDER BY id"):
        for item in str(row['attachment_path'] or '').split(';'):
            item = item.strip()
            if item:
                refs.append((row['id'], item))
    return refs


def copy_attachments(refs, source_db, roots, target_root, allow_missing, report):
    """把旧附件复制到 target_root/wbs，返回任务附件路径映射。"""
    if not refs:
        return {}
    if not roots:
        roots = candidate_attachment_roots(source_db)
    if not roots:
        if allow_missing:
            missing = [{'task_id': tid, 'path': raw} for tid, raw in refs]
            report['warnings'].append('未找到附件目录，%d 个附件引用按缺失处理' % len(missing))
            report['missing_attachments'] = missing
            report['counts']['attachments_missing'] = len(missing)
            return {}
        raise RuntimeError('未找到附件目录，请用 --attachments 指定旧包 app/plugins/wbs/uploads')

    # 建索引：相对路径 + 文件名（兼容编码、大小写和前缀差异）
    index = build_attachment_index(roots)

    os.makedirs(os.path.join(target_root, 'wbs'), exist_ok=True)
    mapping = {}
    missing = []
    copied = 0
    reused = 0
    for task_id, raw in refs:
        if is_external(raw):
            report['warnings'].append('任务 %s 的附件是外链，未复制：%s' % (task_id, raw))
            mapping.setdefault(task_id, []).append(raw)
            continue
        base = os.path.basename(normalize_path(raw))
        candidates = find_attachment_candidates(raw, index)
        # 去重
        uniq = []
        for c in candidates:
            if c not in uniq:
                uniq.append(c)
        if not uniq:
            if allow_missing:
                missing.append({'task_id': task_id, 'path': raw})
                report['warnings'].append('任务 %s 附件缺失：%s' % (task_id, raw))
                continue
            raise RuntimeError('任务 %s 的附件找不到：%s（可用 --attachments 指定目录，'
                               '或 --allow-missing-attachments 跳过）' % (task_id, raw))
        if len(uniq) > 1:
            same_hash = len({sha256_file(c) for c in uniq}) == 1
            if not same_hash:
                raise RuntimeError('附件 %s 在多个目录存在且内容不同，拒绝猜测：%s' % (raw, uniq))
        src = uniq[0]
        target_name = os.path.basename(src)
        target_path = os.path.join(target_root, 'wbs', target_name)
        if os.path.exists(target_path):
            if sha256_file(target_path) == sha256_file(src):
                reused += 1
            else:
                stem, ext = os.path.splitext(target_name)
                target_name = '%s_%s%s' % (stem, sha256_file(src)[:8], ext)
                target_path = os.path.join(target_root, 'wbs', target_name)
                shutil.copy2(src, target_path)
                copied += 1
        else:
            shutil.copy2(src, target_path)
            copied += 1
        mapping.setdefault(task_id, []).append('wbs/' + target_name)

    report['counts']['attachments_copied'] = copied
    report['counts']['attachments_reused'] = reused
    report['counts']['attachments_missing'] = len(missing)
    if missing:
        report['missing_attachments'] = missing
    return mapping


def write_target(src, source_path, target, tmp_db, target_attachments, allow_missing, report):
    con = sqlite3.connect(tmp_db)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys = ON')

    # users
    import_users(src, con, report)

    # projects
    pcols = columns(src, 'wbs_projects')
    rows = src.execute('SELECT * FROM wbs_projects ORDER BY id').fetchall()
    old_to_new_project = {}
    projects = []
    for row in rows:
        data = {c: row[i] for i, c in enumerate(pcols)}
        p = map_project(data)
        p['id'] = data.get('id')
        old_to_new_project[data.get('id')] = data.get('id')
        projects.append(p)
    for p in projects:
        con.execute(
            '''INSERT INTO wbs_projects
               (id,name,description,owner,start_date,end_date,status,created_at,updated_at,
                participants,approver,approval_status,project_type,created_by,product_code,
                version_no,build_id,version_product,group_tag)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            tuple(p[k] for k in PROJECT_FIELDS))
    report['counts']['wbs_projects'] = len(projects)

    # tasks (first without attachment_path, then rewrite after copy)
    tcols = columns(src, 'wbs_tasks')
    trows = src.execute('SELECT * FROM wbs_tasks ORDER BY id').fetchall()
    tasks = []
    for row in trows:
        data = {c: row[i] for i, c in enumerate(tcols)}
        t = map_task(data, old_to_new_project, report)
        t['id'] = data.get('id')
        tasks.append(t)
    validate_wbs(projects, tasks, report)
    refs = collect_attachment_refs(tasks)
    task_map = copy_attachments(refs, source_path, report.get('_attachment_roots') or [],
                                target_attachments, allow_missing, report)
    for t in tasks:
        t['attachment_path'] = ';'.join(task_map.get(t['id'], []))
    for t in tasks:
        con.execute(
            '''INSERT INTO wbs_tasks
               (id,project_id,wbs_code,parent_id,name,work_content,owner,collaborators,
                plan_start,plan_end,deliverable,status,progress,sort_order,priority,
                attachment_path,participants,notes,approval_status,remark,version_no,
                version_product,task_type,demand_no,version_mode,dates_auto)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            tuple(t[k] for k in TASK_FIELDS))
    report['counts']['wbs_tasks'] = len(tasks)
    con.commit()

    # 校验
    integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
    report['target_integrity_check'] = integrity
    if integrity != 'ok':
        raise RuntimeError('目标库完整性校验失败：%s' % integrity)
    fk = con.execute('PRAGMA foreign_key_check').fetchall()
    if fk:
        raise RuntimeError('目标库外键校验失败：%s' % (fk[:5],))
    if con.execute('SELECT COUNT(*) FROM users').fetchone()[0] != len(report['users']):
        raise RuntimeError('用户计数不一致')
    if con.execute('SELECT COUNT(*) FROM wbs_projects').fetchone()[0] != len(projects):
        raise RuntimeError('WBS 项目计数不一致')
    if con.execute('SELECT COUNT(*) FROM wbs_tasks').fetchone()[0] != len(tasks):
        raise RuntimeError('WBS 任务计数不一致')
    con.close()


def main():
    ap = argparse.ArgumentParser(description='V13 business.db → 当前版本 WBS/用户专用库')
    ap.add_argument('--source', required=True, help='旧版 business.db')
    ap.add_argument('--target', required=True, help='输出 business.db')
    ap.add_argument('--attachments', action='append', default=[],
                    help='旧附件根目录，可重复；缺省自动推断')
    ap.add_argument('--target-attachments', default='',
                    help='输出附件根目录，默认与目标库同级的 wbs_uploads')
    ap.add_argument('--allow-missing-attachments', action='store_true',
                    help='附件缺失时继续，保留空引用并写报告')
    ap.add_argument('--app-dir', default='',
                    help='新系统 app 目录；用于按当前系统代码现场建空白库')
    ap.add_argument('--template-db', default='',
                    help='空白库模板；独立图形工具使用，复制模板后只写入用户与 WBS')
    ap.add_argument('--force', action='store_true', help='目标已存在时覆盖（先备份）')
    ap.add_argument('--dry-run', action='store_true', help='只检查旧库并生成报告，不写目标')
    args = ap.parse_args()

    global APP_DIR
    if args.app_dir:
        APP_DIR = os.path.abspath(args.app_dir)
        if not os.path.isfile(os.path.join(APP_DIR, 'app.py')):
            raise SystemExit('--app-dir 不是新系统 app 目录：%s' % APP_DIR)

    template_db = os.path.abspath(args.template_db) if args.template_db else ''
    if template_db:
        if not os.path.isfile(template_db):
            raise SystemExit('空白库模板不存在：%s' % template_db)
        try:
            validate_template_db(template_db)
        except Exception as e:
            raise SystemExit(str(e))
    if not args.dry_run and not template_db and not args.app_dir:
        raise SystemExit('转换需要 --template-db 空白模板，或 --app-dir 新系统目录')

    source = os.path.abspath(args.source)
    target = os.path.abspath(args.target)
    if not os.path.isfile(source):
        raise SystemExit('源库不存在：%s' % source)
    if os.path.exists(target) and not args.force and not args.dry_run:
        raise SystemExit('目标已存在：%s（确认覆盖请加 --force）' % target)

    report = {
        'source_db': source,
        'target_db': target,
        'template_db': template_db,
        'started_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'counts': {},
        'warnings': [],
    }
    src = sqlite3.connect(source)
    src.row_factory = sqlite3.Row
    src.execute('PRAGMA query_only = ON')
    required = {'users', 'wbs_projects', 'wbs_tasks'}
    missing = required - {r[0] for r in src.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if missing:
        raise SystemExit('源库缺少表：%s，不是可迁移的 V13 business.db' % ', '.join(sorted(missing)))
    integrity = src.execute('PRAGMA integrity_check').fetchone()[0]
    report['source_integrity_check'] = integrity
    if integrity != 'ok':
        raise SystemExit('源库完整性校验失败：%s' % integrity)
    report['source_schema_version'] = scalar(src, 'SELECT MAX(version) FROM schema_version') \
        if table_exists(src, 'schema_version') else None
    report['source_counts'] = {
        'users': scalar(src, 'SELECT COUNT(*) FROM users'),
        'wbs_projects': scalar(src, 'SELECT COUNT(*) FROM wbs_projects'),
        'wbs_tasks': scalar(src, 'SELECT COUNT(*) FROM wbs_tasks'),
    }
    report['_attachment_roots'] = args.attachments or candidate_attachment_roots(source)
    refs = attachment_refs_from_db(src)
    report['attachment_preview'] = attachment_preview(refs, report['_attachment_roots'])
    if args.dry_run:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    target_attachments = args.target_attachments or os.path.join(os.path.dirname(target), 'wbs_uploads')
    target_attachments = os.path.abspath(target_attachments)
    report['target_attachments'] = target_attachments

    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    tmp_db = target + '.converting_%s.db' % stamp
    tmp_attach = target_attachments + '.converting_%s' % stamp
    backup_path = ''
    try:
        if os.path.exists(target):
            backup_path = target + '.before_convert_%s.bak' % stamp
            shutil.copy2(target, backup_path)
            report['target_backup'] = backup_path
        if template_db:
            shutil.copy2(template_db, tmp_db)
        else:
            build_blank_db(tmp_db)
        if os.path.isdir(tmp_attach):
            shutil.rmtree(tmp_attach)
        os.makedirs(tmp_attach, exist_ok=True)
        write_target(src, source, target, tmp_db, tmp_attach, args.allow_missing_attachments, report)
        # 附件目录先落位，再原子替换库文件
        if os.path.isdir(target_attachments):
            if args.force:
                old_attach = target_attachments + '.before_convert_%s' % stamp
                os.rename(target_attachments, old_attach)
                report['attachments_backup'] = old_attach
            else:
                raise RuntimeError('附件目标已存在：%s（确认覆盖请加 --force）' % target_attachments)
        os.replace(tmp_attach, target_attachments)
        os.replace(tmp_db, target)
        report['finished_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        report['target_sha256'] = sha256_file(target)
        report['success'] = True
        report_path = target + '.migration_report_%s.json' % stamp
        with open(report_path, 'w', encoding='utf-8') as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(json.dumps({k: report[k] for k in (
            'success', 'source_db', 'target_db', 'counts', 'warnings',
            'target_sha256', 'target_attachments')}, ensure_ascii=False, indent=2))
        print('迁移报告：%s' % report_path)
    except Exception as e:
        for p in (tmp_db, tmp_attach):
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
            elif os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        report['success'] = False
        report['error'] = str(e)
        print(json.dumps(report, ensure_ascii=False, indent=2), file=sys.stderr)
        raise


if __name__ == '__main__':
    main()
