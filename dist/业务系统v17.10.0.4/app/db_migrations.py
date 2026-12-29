# -*- coding: utf-8 -*-
"""
数据库迁移管理：schema_version 记录版本号，按版本跑增量迁移。
【v10.3.0 方案A】schema.sql 已是唯一权威建表源（51张表全量定义）；
本模块仅保留两职责：
  1) 兼容历史库的幂等兜底（CREATE TABLE IF NOT EXISTS，重复执行无副作用）
  2) 增量迁移 run_migrations（未来新版本只在此追加 ALTER/新增列，不回改 schema.sql）
"""
import json
import os
import re
import shutil
import sqlite3
from datetime import datetime


def get_db():
    from flask import g, current_app
    if 'db' not in g:
        g.db = sqlite3.connect(current_app.config['DATABASE'])
        g.db.row_factory = sqlite3.Row
        g.db.execute('PRAGMA foreign_keys = ON')
    return g.db


def _get_version(db):
    """读当前 schema 版本，没有就返回 0"""
    try:
        row = db.execute('SELECT version FROM schema_version ORDER BY applied_at DESC LIMIT 1').fetchone()
        return row['version'] if row else 0
    except Exception:
        return 0


def _set_version(db, version, note=''):
    db.execute('INSERT OR IGNORE INTO schema_version (version, note, applied_at) VALUES (?,?,?)',
                (version, note, datetime.now().strftime('%Y-%m-%d %H:%M:%S')))


# ============================================================
# 核心表（基底常驻：用户、插件注册、订阅关系、版本记录）
# ============================================================
def init_core_tables():
    db = get_db()
    # users 表结构与 schema.sql 权威定义保持一致（display_name/is_active）
    db.execute('''CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL UNIQUE, password TEXT NOT NULL,
        display_name TEXT, role TEXT DEFAULT 'user', is_active INTEGER DEFAULT 1,
        created_at TEXT DEFAULT (datetime('now','localtime')))''')
    # 兼容历史库（旧结构为 name/department）：补齐 display_name/is_active
    cols = [r[1] for r in db.execute('PRAGMA table_info(users)').fetchall()]
    if 'display_name' not in cols:
        db.execute("ALTER TABLE users ADD COLUMN display_name TEXT")
    if 'is_active' not in cols:
        db.execute("ALTER TABLE users ADD COLUMN is_active INTEGER DEFAULT 1")
    if 'email' not in cols:
        db.execute("ALTER TABLE users ADD COLUMN email TEXT DEFAULT ''")
    db.execute('''CREATE TABLE IF NOT EXISTS plugin_registry (
        id TEXT PRIMARY KEY, name TEXT, icon TEXT, grp TEXT, core INTEGER DEFAULT 0,
        description TEXT, endpoint TEXT, tables TEXT, enabled INTEGER DEFAULT 1,
        install_type TEXT DEFAULT 'builtin')''')
    db.execute('''CREATE TABLE IF NOT EXISTS user_plugins (
        user_id INTEGER, plugin_id TEXT, subscribed_at TEXT,
        PRIMARY KEY (user_id, plugin_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS schema_version (
        version INTEGER PRIMARY KEY, note TEXT, applied_at TEXT)''')
    db.commit()


# ============================================================
# WBS 插件表（自己管，不污染其他插件）
# ============================================================
def init_wbs_tables():
    db = get_db()
    db.execute('''CREATE TABLE IF NOT EXISTS wbs_projects (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT, description TEXT, owner TEXT, participants TEXT,
        start_date TEXT, end_date TEXT, status TEXT DEFAULT '进行中',
        product_code TEXT DEFAULT '', version_no TEXT DEFAULT '', version_product TEXT DEFAULT '',
        group_tag TEXT DEFAULT '',
        created_at TEXT, updated_at TEXT)''')
    db.execute('''CREATE TABLE IF NOT EXISTS wbs_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER, wbs_code TEXT, parent_id INTEGER DEFAULT 0,
        name TEXT, work_content TEXT, owner TEXT, collaborators TEXT,
        plan_start TEXT, plan_end TEXT, deliverable TEXT,
        priority TEXT DEFAULT 'P2中', attachment_path TEXT,
        notes TEXT,
        status TEXT DEFAULT '未开始', progress INTEGER DEFAULT 0,
        sort_order INTEGER DEFAULT 0,
        approval_status TEXT DEFAULT '已通过',
        remark TEXT,
        version_no TEXT DEFAULT '',
        version_product TEXT DEFAULT '',
        version_mode TEXT DEFAULT 'demand',
        task_type TEXT DEFAULT '',
        demand_no TEXT DEFAULT '',
        FOREIGN KEY (project_id) REFERENCES wbs_projects(id) ON DELETE CASCADE)''')
    db.commit()


# v12.4.8 清理：外部技术需求插件表（tech_requirements/tech_req_logs）已随 8 模块业务表一并删除，
# 原 init_tech_req_tables() 建表函数移除（避免新库迁移重建已废弃表）


# ============================================================
# 迁移脚本：版本号递增，每步幂等

# 以后加字段就在这里加一个 _migrate_vX 函数
# ============================================================
def _migrate_v16_wbs_demand_tasks(db):
    '''把老版「DO-单号-T01」自动任务改成项目内数值 WBS，并回填需求单号。

    老代码把需求单号当 WBS 编号用，导致序号不是 1/1.1 这类层级编号、
    任务也没有 demand_no，WBS 页面无法跳回需求工单。这里按项目分组，
    生成一个数值阶段行（如 8），原任务挂成子任务（8.1/8.2）。
    '''
    try:
        rows = db.execute("SELECT * FROM wbs_tasks WHERE wbs_code LIKE 'DO-%' OR wbs_code LIKE 'DT-%'").fetchall()
    except sqlite3.OperationalError:
        return
    groups = {}
    for r in rows:
        m = re.match(r'^((?:DO|DT)-\d{8}-\d+)-T(\d+)$', (r['wbs_code'] or '').strip())
        if not m:
            continue
        groups.setdefault((r['project_id'], m.group(1)), []).append((int(m.group(2)), r))
    for (pid, demand_no), items in groups.items():
        codes = [x[0] for x in db.execute(
            'SELECT wbs_code FROM wbs_tasks WHERE project_id=?', (pid,)).fetchall()]
        used_bases = set()
        for code in codes:
            m = re.match(r'^(\d+)(?:\.|$)', (code or '').strip())
            if m:
                used_bases.add(int(m.group(1)))
        parent_no = 1
        while parent_no in used_bases:
            parent_no += 1
        parent_code = str(parent_no)
        items = sorted(items, key=lambda x: (x[0], x[1]['id']))
        starts = [x[1]['plan_start'] for x in items if x[1]['plan_start']]
        ends = [x[1]['plan_end'] for x in items if x[1]['plan_end']]
        cur = db.execute(
            "INSERT INTO wbs_tasks "
            "(project_id, wbs_code, parent_id, name, work_content, owner, plan_start, plan_end, "
            " deliverable, priority, status, progress, approval_status, demand_no, task_type) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, parent_code, 0, ('需求交付 · %s' % demand_no)[:120],
             '来源需求工单 %s；共 %d 条交付任务' % (demand_no, len(items)),
             '', min(starts) if starts else '', max(ends) if ends else '',
             '', 'P2中', '未开始', 0, '已通过', demand_no, '需求交付'))
        parent_id = cur.lastrowid
        for idx, (_seq, task) in enumerate(items, 1):
            db.execute(
                "UPDATE wbs_tasks SET wbs_code=?, parent_id=?, demand_no=?, "
                "task_type=COALESCE(NULLIF(task_type,''), '需求交付') WHERE id=?",
                ('%d.%d' % (parent_no, idx), parent_id, demand_no, task['id']))


# ============================================================
MIGRATIONS = [
    # (版本号, 说明, 函数)
    # v1: 初始 schema
    (1, '初始表结构', None),
    # v2: wbs_tasks 加 priority/attachment_path/notes 字段
    (2, 'wbs_tasks 加 priority/attachment_path/notes', None),
    # v3: wbs_projects 加 participants 字段
    (3, 'wbs_projects 加 participants', None),
    # v4: wbs_tasks 加 approval_status / wbs_projects 加 approver+approval_status / wbs_tasks 加 remark
    (4, '两级审批字段+任务备注', None),
    # v5: 方案A数据库地基 —— plugin_registry 加 tables 列（表清单登记）+ 新建 approval_requests 统一审批表
    (5, 'v10.3.1: plugin_registry.tables + approval_requests 统一审批表', None),
    # v6: v12.1.0 平台定位 —— plugin_registry 加 enabled 列（平台级启停）+ 三级角色（老库 admin → platform_admin）
    (6, 'v12.1.0: plugin_registry.enabled + 三级角色', None),
    # v7: v12.4.1 平台 AI 助手 —— ai_providers（模型服务商配置）+ ai_chat_logs（问答记录，仅平台管理员）
    (7, 'v12.4.1: ai_providers + ai_chat_logs', None),
    # v8: v12.4.5 插件表管理 —— plugin_tables（插件逻辑表名 → 平台分配实际表名的登记表）
    (8, 'v12.4.5: plugin_tables 表名登记（统一建表入口 + 撞名自动分配）', None),
    # v9: v12.5.17 用户管理 —— users 加 deleted 列（删除用户=软删标记，列表隐藏/禁登录，历史归属保留）
    (9, 'v12.5.17: users.deleted 软删标记', None),
    # v15: v17 WBS 版本关联 —— 任务表补版本、任务类型、需求单号（11-14 已被历史迁移占用，必须递增）
    (15, 'v17: wbs_tasks 版本关联与交付任务类型', None),
    (16, 'v17.1.4: 修正自动任务 WBS 编号并回填需求单号', None),
    (17, 'v17.8.6: WBS 项目默认版本与任务继承', None),
    (18, 'v17.8.7: WBS 任务级版本与版本全链路', None),
    (19, 'v17.8.27: WBS 项目组标签（按【组名】前缀回填，仅展示/筛选）', None),
    (20, 'v17.8.28: 锁定变更审批（方案/测试方案/版本范围的解除申请）', None),
    (21, 'v17.8.28.5: 用户注册申请与平台管理员审批', None),
    (22, 'v17.8.29: 部门测试插件编号 quality_testing → dept_testing（库/附件/表登记/订阅/启停）', None),
    (23, 'v17.9.13: 邮件提醒（用户邮箱 + 配置/队列/去重表）', None),
    (24, 'v17.9.15.6: WBS 项目补 product_code 等版本归属列（修复版本一键展开 500）', None),
    (25, 'v17.9.27: 操作日志补项目/任务归属，废弃重复的 wbs_project_trail', None),
]


def _clean_wbs_date_format(db):
    """v12.5.11：历史数据中 plan_start/plan_end 带 '00:00:00' 的统一归一化为 YYYY-MM-DD（幂等，无条件执行）"""
    for col in ('plan_start', 'plan_end'):
        db.execute(f"UPDATE wbs_tasks SET {col}=substr({col},1,10) WHERE {col} LIKE '____-__-__ __:__:__'")


def _copy_sqlite_snapshot(src_path, dst_path):
    """用 SQLite backup API 复制运行中的库，避免只拷主文件漏掉 WAL 里的数据。"""
    if not os.path.isfile(src_path) or os.path.exists(dst_path):
        return False
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    src = sqlite3.connect(src_path, timeout=10.0)
    dst = sqlite3.connect(dst_path, timeout=10.0)
    try:
        src.backup(dst)
        dst.commit()
        dst.execute('PRAGMA integrity_check').fetchone()
    finally:
        dst.close()
        src.close()
    return True


def _db_table_counts(path, tables):
    if not path or not os.path.isfile(path):
        return {}
    out = {}
    con = sqlite3.connect(path, timeout=10.0)
    try:
        for t in tables:
            try:
                out[t] = con.execute('SELECT COUNT(*) FROM %s' % t).fetchone()[0]
            except sqlite3.Error:
                out[t] = None
    finally:
        con.close()
    return out


def _dir_file_count(path):
    if not path or not os.path.isdir(path):
        return 0
    return sum(len(files) for _, _, files in os.walk(path))


def _migrate_v22_quality_testing_to_dept(db, note=''):
    """v17.8.29.0：部门测试插件编号 quality_testing → dept_testing。

    插件 id 同时决定蓝图名、URL 前缀、独立库文件名和附件目录；只改目录名会
    导致新插件读到空库。本迁移在插件注册/建表之前执行：
      1. 复制独立库（SQLite 一致性快照，不覆盖已存在的 dept_testing.db）；
      2. 复制附件目录（不删除旧目录，失败可回退）；
      3. 把 plugin_tables 的逻辑表登记整体换到新 id，保留 qt_* 实际表名；
      4. 把用户订阅、启停状态迁到新 id；
      5. 旧库留在 data/ 下，由既有孤岛清理逻辑归档，不直接删除。
    """
    app_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.join(app_dir, 'data')
    old_id, new_id = 'quality_testing', 'dept_testing'
    old_db = os.path.join(data_dir, old_id + '.db')
    new_db = os.path.join(data_dir, new_id + '.db')
    old_up = os.path.join(data_dir, old_id + '_uploads')
    new_up = os.path.join(data_dir, new_id + '_uploads')
    report_path = os.path.join(data_dir, new_id + '_migration_v22.json')
    actions = []
    tables = ('qt_campaigns', 'qt_rounds', 'qt_cases', 'qt_defects', 'qt_artifacts', 'qt_reports')
    source_counts = _db_table_counts(old_db, tables)
    source_files = _dir_file_count(old_up)

    try:
        if _copy_sqlite_snapshot(old_db, new_db):
            actions.append('复制独立库 %s → %s' % (os.path.basename(old_db), os.path.basename(new_db)))
    except Exception as e:
        # 迁移失败不能静默继续，否则新插件会读空库。抛出让启动显式失败。
        raise RuntimeError('部门测试独立库迁移失败：%s' % e)

    try:
        if os.path.isdir(old_up) and not os.path.isdir(new_up):
            shutil.copytree(old_up, new_up)
            actions.append('复制附件目录 %s → %s' % (os.path.basename(old_up), os.path.basename(new_up)))
    except Exception as e:
        raise RuntimeError('部门测试附件目录迁移失败：%s' % e)

    # 表登记：实际表名不变，只换归属插件。若新 id 下已有登记则保留新登记，不覆盖。
    try:
        has_new_tables = db.execute(
            'SELECT 1 FROM plugin_tables WHERE plugin_id=? LIMIT 1', (new_id,)).fetchone()
        if not has_new_tables:
            db.execute('UPDATE plugin_tables SET plugin_id=? WHERE plugin_id=?', (new_id, old_id))
            actions.append('plugin_tables 登记切换到 %s' % new_id)
    except Exception as e:
        actions.append('plugin_tables 迁移跳过：%s' % e)

    # 用户订阅：先合并新 id，再删旧 id，避免主键冲突。
    try:
        db.execute('''INSERT OR IGNORE INTO user_plugins (user_id, plugin_id, subscribed_at)
                      SELECT user_id, ?, subscribed_at FROM user_plugins WHERE plugin_id=?''',
                   (new_id, old_id))
        db.execute('DELETE FROM user_plugins WHERE plugin_id=?', (old_id,))
    except Exception as e:
        actions.append('user_plugins 迁移跳过：%s' % e)

    # 插件注册表：保留原 enabled/install_type，避免升级后插件被停用。
    try:
        has_new = db.execute('SELECT 1 FROM plugin_registry WHERE id=?', (new_id,)).fetchone()
        if not has_new:
            db.execute('UPDATE plugin_registry SET id=? WHERE id=?', (new_id, old_id))
            actions.append('plugin_registry 行切换到 %s' % new_id)
        else:
            old = db.execute('SELECT enabled FROM plugin_registry WHERE id=?', (old_id,)).fetchone()
            if old and old['enabled'] is not None:
                db.execute('UPDATE plugin_registry SET enabled=? WHERE id=?', (old['enabled'], new_id))
            db.execute('DELETE FROM plugin_registry WHERE id=?', (old_id,))
            actions.append('plugin_registry 旧行合并到 %s' % new_id)
    except Exception as e:
        actions.append('plugin_registry 迁移跳过：%s' % e)

    # 迁移证据：记录切换瞬间的源/目标计数。后续测试数据和附件还会增长，
    # 不能拿“现在的数字”去和旧库比，必须以这份快照为准。
    if source_counts and not os.path.exists(report_path):
        try:
            report = {
                'from': old_id,
                'to': new_id,
                'migrated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'source_db': old_db,
                'target_db': new_db,
                'source_counts': source_counts,
                'target_counts': _db_table_counts(new_db, tables),
                'source_upload_files': source_files,
                'target_upload_files': _dir_file_count(new_up),
                'actions': actions,
            }
            with open(report_path, 'w', encoding='utf-8') as fh:
                json.dump(report, fh, ensure_ascii=False, indent=2)
            actions.append('写入迁移证据 %s' % os.path.basename(report_path))
        except Exception as e:
            actions.append('迁移证据写入失败：%s' % e)

    try:
        db.execute('''INSERT INTO operation_logs (module, action, detail, operator)
                      VALUES ('平台', '插件编号迁移', ?, '系统')''',
                   ('部门测试：quality_testing → dept_testing；' + '；'.join(actions),))
    except Exception:
        pass
    db.commit()
    if actions:
        print('[插件迁移] 部门测试编号切换：' + '；'.join(actions), flush=True)


def run_migrations():
    """按版本号跑迁移，已跑过的跳过"""
    db = get_db()
    current = _get_version(db)
    for ver, note, _fn in MIGRATIONS:
        if ver <= current:
            continue
        # 每个迁移的具体 ALTER TABLE 在这里写（幂等：重复跑不报错）
        if ver == 2:
            for col, ddl in [('priority', "TEXT DEFAULT 'P2中'"),
                             ('attachment_path', 'TEXT'),
                             ('notes', 'TEXT')]:
                try:
                    db.execute(f'ALTER TABLE wbs_tasks ADD COLUMN {col} {ddl}')
                except sqlite3.OperationalError:
                    pass  # 字段已存在
        elif ver == 3:
            try:
                db.execute("ALTER TABLE wbs_projects ADD COLUMN participants TEXT")
            except sqlite3.OperationalError:
                pass
        elif ver == 4:
            # 两级审批：任务审批状态；项目审批人+审批状态；任务备注
            for col, ddl in [('approval_status', "TEXT DEFAULT '已通过'"),
                             ('remark', 'TEXT')]:
                try:
                    db.execute(f'ALTER TABLE wbs_tasks ADD COLUMN {col} {ddl}')
                except sqlite3.OperationalError:
                    pass
            for col, ddl in [('approver', 'TEXT'),
                             ('approval_status', "TEXT DEFAULT '已通过'")]:
                try:
                    db.execute(f'ALTER TABLE wbs_projects ADD COLUMN {col} {ddl}')
                except sqlite3.OperationalError:
                    pass
        elif ver == 15:
            for col, ddl in [('version_no', "TEXT DEFAULT ''"),
                             ('version_product', "TEXT DEFAULT ''"),
                             ('task_type', "TEXT DEFAULT ''"),
                             ('demand_no', "TEXT DEFAULT ''")]:
                try:
                    db.execute(f'ALTER TABLE wbs_tasks ADD COLUMN {col} {ddl}')
                except sqlite3.OperationalError:
                    pass
        elif ver == 5:
            # 方案A地基：plugin_registry 加 tables 列（表清单登记）
            cols = [r[1] for r in db.execute('PRAGMA table_info(plugin_registry)').fetchall()]
            if 'tables' not in cols:
                try:
                    db.execute('ALTER TABLE plugin_registry ADD COLUMN tables TEXT')
                except sqlite3.OperationalError:
                    pass
            # 统一审批表（旧库升级时补建，幂等）
            db.execute('''CREATE TABLE IF NOT EXISTS approval_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                plugin_id TEXT, record_type TEXT, record_id INTEGER,
                requester_id INTEGER, action TEXT, payload TEXT,
                status TEXT DEFAULT '待审批', reviewer_id INTEGER,
                review_comment TEXT,
                created_at TEXT DEFAULT (datetime('now','localtime')),
                reviewed_at TEXT)''')
        elif ver == 6:
            # v12.1.0 三级角色：老库两级 'admin' 全部升级为 'platform_admin'
            try:
                db.execute("UPDATE users SET role='platform_admin' WHERE role='admin'")
            except sqlite3.OperationalError:
                pass
            # users 补 department 列（用户管理创建/编辑引用，v10.5.0 缺失会导致建用户报错）
            ucols = [r[1] for r in db.execute('PRAGMA table_info(users)').fetchall()]
            if 'department' not in ucols:
                try:
                    db.execute('ALTER TABLE users ADD COLUMN department TEXT')
                except sqlite3.OperationalError:
                    pass
            # plugin_registry 加 enabled 列（平台级启用/停用）
            cols = [r[1] for r in db.execute('PRAGMA table_info(plugin_registry)').fetchall()]
            if 'enabled' not in cols:
                try:
                    db.execute('ALTER TABLE plugin_registry ADD COLUMN enabled INTEGER DEFAULT 1')
                except sqlite3.OperationalError:
                    pass
            # install_type：builtin=平台内置 / upload=管理页上传安装（仅 upload 可卸载）
            if 'install_type' not in cols:
                try:
                    db.execute("ALTER TABLE plugin_registry ADD COLUMN install_type TEXT DEFAULT 'builtin'")
                except sqlite3.OperationalError:
                    pass
        elif ver == 7:
            # v12.4.1 平台 AI 助手：模型服务商配置 + 问答记录（仅平台管理员使用）
            db.execute('''CREATE TABLE IF NOT EXISTS ai_providers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                api_url TEXT,
                api_key TEXT DEFAULT '',
                models TEXT DEFAULT '',
                default_model TEXT DEFAULT '',
                enabled INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now','localtime')),
                updated_at TEXT DEFAULT (datetime('now','localtime')))''')
            db.execute('''CREATE TABLE IF NOT EXISTS ai_chat_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_id INTEGER,
                model TEXT,
                question TEXT,
                answer TEXT,
                created_at TEXT DEFAULT (datetime('now','localtime')))''')
        elif ver == 8:
            # v12.4.5 插件表名登记：插件声明的逻辑表名 → 平台分配的实际表名
            # - 同一插件同一逻辑名唯一（重装沿用，不漂移）
            # - 实际表名全局唯一（撞名自动分配 _2/_3 后缀）
            db.execute('''CREATE TABLE IF NOT EXISTS plugin_tables (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                plugin_id TEXT NOT NULL,
                logical_name TEXT NOT NULL,
                actual_name TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now','localtime')),
                UNIQUE (plugin_id, logical_name),
                UNIQUE (actual_name))''')
        elif ver == 9:
            # v12.5.17 用户管理：users 加 deleted 软删标记（删除用户=隐藏列表+禁登录，保留历史归属）
            ucols = [r[1] for r in db.execute('PRAGMA table_info(users)').fetchall()]
            if 'deleted' not in ucols:
                try:
                    db.execute('ALTER TABLE users ADD COLUMN deleted INTEGER DEFAULT 0')
                except sqlite3.OperationalError:
                    pass
        elif ver == 16:
            _migrate_v16_wbs_demand_tasks(db)
        elif ver == 17:
            # v17.8.6：计划级默认版本 + 任务继承。
            # 项目上保存默认产品/版本；任务用 version_mode 标记 inherit/explicit/none，
            # 老任务凡已填版本的一律视为 explicit，保持原有归属不变。
            for col, ddl in [('version_no', "TEXT DEFAULT ''"),
                             ('version_product', "TEXT DEFAULT ''")]:
                try:
                    db.execute(f'ALTER TABLE wbs_projects ADD COLUMN {col} {ddl}')
                except sqlite3.OperationalError:
                    pass
            try:
                db.execute("ALTER TABLE wbs_tasks ADD COLUMN version_mode TEXT DEFAULT 'inherit'")
            except sqlite3.OperationalError:
                pass
            db.execute("UPDATE wbs_tasks SET version_mode='explicit' "
                       "WHERE COALESCE(version_no,'')<>'' AND COALESCE(version_mode,'inherit')='inherit'")
            # 老项目若全部任务只指向同一个版本，回填项目默认版本，避免升级后项目仍显示“未关联”。
            for proj in db.execute('SELECT id FROM wbs_projects').fetchall():
                versions = db.execute(
                    "SELECT DISTINCT version_no, COALESCE(version_product,'') AS version_product "
                    "FROM wbs_tasks WHERE project_id=? AND COALESCE(version_no,'')<>''",
                    (proj['id'],)).fetchall()
                if len(versions) == 1:
                    db.execute('UPDATE wbs_projects SET version_no=?, version_product=? WHERE id=?',
                               (versions[0]['version_no'], versions[0]['version_product'], proj['id']))
        elif ver == 22:
            _migrate_v22_quality_testing_to_dept(db, note)
        elif ver == 23:
            # v17.9.13.0：邮件提醒基础。只做“新待办一次入口提醒”，不催办、不逐条发。
            # users 加邮箱；注册申请也收邮箱，审批通过后直接迁入。
            for table, col in (('users', 'email'), ('user_registrations', 'email')):
                try:
                    db.execute("ALTER TABLE %s ADD COLUMN %s TEXT DEFAULT ''" % (table, col))
                except sqlite3.OperationalError:
                    pass
            from email_service import ensure_tables as _ensure_email_tables
            _ensure_email_tables(db)
        elif ver == 24:
            # v17.9.15.6：版本详情“展开到 WBS”会写 wbs_projects.product_code，
            # 但历史库和早期建库脚本都没有这一列，导致 POST /expand-wbs 直接 500。
            for col, ddl in (('product_code', "TEXT DEFAULT ''"),
                             ('version_no', "TEXT DEFAULT ''"),
                             ('version_product', "TEXT DEFAULT ''"),
                             ('group_tag', "TEXT DEFAULT ''")):
                try:
                    db.execute(f'ALTER TABLE wbs_projects ADD COLUMN {col} {ddl}')
                except sqlite3.OperationalError:
                    pass
            db.execute("UPDATE wbs_projects SET product_code=version_product "
                       "WHERE COALESCE(product_code,'')='' AND COALESCE(version_product,'')<>''")
        elif ver == 25:
            # v17.9.27：项目留痕不再单独建表，统一复用 operation_logs。
            # 补项目/任务归属，项目页按 project_id 过滤；旧记录保持为空，不猜归属。
            for col, ddl in (('project_id', 'INTEGER'), ('task_id', 'INTEGER')):
                try:
                    db.execute(f'ALTER TABLE operation_logs ADD COLUMN {col} {ddl}')
                except sqlite3.OperationalError:
                    pass
            db.execute('CREATE INDEX IF NOT EXISTS idx_oplogs_project '
                       'ON operation_logs(project_id, id DESC)')
            # v17.9.27 的过渡表未被正式交付，直接清掉，避免两套记录并存。
            db.execute('DROP TABLE IF EXISTS wbs_project_trail')
        elif ver == 21:
            # v17.8.28.5：公开注册只落申请，不直接写 users；平台管理员审批通过后才建账号。
            db.execute('''CREATE TABLE IF NOT EXISTS user_registrations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                status TEXT DEFAULT '待审批',
                reject_reason TEXT DEFAULT '',
                reviewed_by TEXT DEFAULT '',
                reviewed_at TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now','localtime'))
            )''')
            db.execute('CREATE INDEX IF NOT EXISTS idx_user_reg_status ON user_registrations(status, id)')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_user_reg_pending ON user_registrations(username) WHERE status='待审批'")
        elif ver == 20:
            # v17.8.28.0：锁定变更审批。所有「已锁定/已冻结」对象要改，先申请、管理员审批。
            # 申请单放平台主库，避免需求工单库和版本库各自维护一套审批口径。
            db.execute('''CREATE TABLE IF NOT EXISTS lock_change_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                plugin TEXT DEFAULT '',
                target_id INTEGER DEFAULT 0,
                target_key TEXT DEFAULT '',
                title TEXT DEFAULT '',
                reason TEXT DEFAULT '',
                extra TEXT DEFAULT '',
                status TEXT DEFAULT '待审批',
                requester TEXT DEFAULT '',
                requester_role TEXT DEFAULT '',
                reviewer TEXT DEFAULT '',
                review_comment TEXT DEFAULT '',
                valid_until TEXT DEFAULT '',
                used_at TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now','localtime')),
                reviewed_at TEXT DEFAULT ''
            )''')
            db.execute('CREATE INDEX IF NOT EXISTS idx_lock_req_status '
                       'ON lock_change_requests(status, kind)')
            db.execute('CREATE INDEX IF NOT EXISTS idx_lock_req_target '
                       'ON lock_change_requests(kind, target_key)')
        elif ver == 19:
            # v17.8.27.0：组标签。组织里没有独立“组”实体，组靠项目名【物理层】这类前缀表达。
            # 这里只做展示/筛选用的轻量字段：从项目名前缀回填，不做权限、不做审批。
            try:
                db.execute("ALTER TABLE wbs_projects ADD COLUMN group_tag TEXT DEFAULT ''")
            except sqlite3.OperationalError:
                pass
            import re as _re_g
            for pj in db.execute("SELECT id, name FROM wbs_projects").fetchall():
                nm = (pj['name'] or '')
                m = _re_g.search(r'【([^】]{1,20})】', nm) or _re_g.search(r'\[([^\]]{1,20})\]', nm)
                if m:
                    db.execute("UPDATE wbs_projects SET group_tag=? WHERE id=?", (m.group(1).strip(), pj['id']))
        elif ver == 18:
            # v17.8.7：版本不再继承计划，改成任务级三选一：
            # demand=跟随来源需求 / explicit=任务指定 / none=不关联。
            try:
                db.execute("ALTER TABLE wbs_tasks ADD COLUMN version_mode TEXT DEFAULT 'demand'")
            except sqlite3.OperationalError:
                pass
            db.execute("UPDATE wbs_tasks SET version_mode='explicit' "
                       "WHERE COALESCE(version_no,'')<>'' AND COALESCE(version_mode,'inherit') IN ('','inherit')")
            db.execute("UPDATE wbs_tasks SET version_mode='demand' "
                       "WHERE COALESCE(version_mode,'inherit') IN ('','inherit') "
                       "AND COALESCE(demand_no,'')<>''")
            db.execute("UPDATE wbs_tasks SET version_mode='none' "
                       "WHERE COALESCE(version_mode,'inherit') IN ('','inherit') "
                       "AND COALESCE(demand_no,'')='' AND COALESCE(version_no,'')=''")
            # 新增列时默认值会把 V13 老任务填成 demand；没有需求单号的“跟随需求”
            # 无法解析出版本，按任务自身信息回填为 explicit / none，避免页面误显示。
            db.execute("UPDATE wbs_tasks SET version_mode='explicit' "
                       "WHERE version_mode='demand' AND COALESCE(demand_no,'')='' "
                       "AND COALESCE(version_no,'')<>''")
            db.execute("UPDATE wbs_tasks SET version_mode='none' "
                       "WHERE version_mode='demand' AND COALESCE(demand_no,'')='' "
                       "AND COALESCE(version_no,'')=''")
            db.execute("CREATE INDEX IF NOT EXISTS idx_wbs_tasks_demand_no ON wbs_tasks(demand_no)")
        _set_version(db, ver, note)
    # v12.5.11：无条件清洗存量日期格式
    _clean_wbs_date_format(db)
    # v17.8.25.0：父任务日期是否由子任务自动推导（1=系统写的，0=人工填的）。
    # 换父 / 删任务时，只有自动推导出来的父任务窗口才允许收窄；
    # 人工填的窗口一律只扩不收，避免系统悄悄改掉用户排好的阶段时间。
    try:
        db.execute("ALTER TABLE wbs_tasks ADD COLUMN dates_auto INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    # 历史版本一键展开时只写了 version_product，没有写 product_code，
    # 导致按产品筛选/资料包回查时项目“看起来没产品”。按版本产品回填一次。
    # v17.9.15.6 结构自愈：即使 schema_version 已到 24，恢复的旧库也可能缺列。
    # 每次启动做一次幂等补齐，保证版本详情“展开到 WBS”不会因缺 product_code 直接 500。
    for col, ddl in (('product_code', "TEXT DEFAULT ''"),
                     ('version_no', "TEXT DEFAULT ''"),
                     ('version_product', "TEXT DEFAULT ''"),
                     ('group_tag', "TEXT DEFAULT ''")):
        try:
            db.execute(f'ALTER TABLE wbs_projects ADD COLUMN {col} {ddl}')
        except sqlite3.OperationalError:
            pass
    try:
        db.execute("UPDATE wbs_projects SET product_code=version_product "
                   "WHERE COALESCE(product_code,'')='' AND COALESCE(version_product,'')<>''")
    except sqlite3.OperationalError:
        pass
    # v17.9.27：恢复旧备份时 schema_version 可能已是 25，但 operation_logs 仍是旧结构；
    # 每次启动做一次幂等补齐，保证项目“操作记录”不会因为缺列 500。
    for col, ddl in (('project_id', 'INTEGER'), ('task_id', 'INTEGER')):
        try:
            db.execute(f'ALTER TABLE operation_logs ADD COLUMN {col} {ddl}')
        except sqlite3.OperationalError:
            pass
    try:
        db.execute('CREATE INDEX IF NOT EXISTS idx_oplogs_project '
                   'ON operation_logs(project_id, id DESC)')
    except sqlite3.OperationalError:
        pass
    # 过渡期如果曾建过 wbs_project_trail，也在这里清掉；正式口径只保留 operation_logs。
    try:
        db.execute('DROP TABLE IF EXISTS wbs_project_trail')
    except sqlite3.OperationalError:
        pass
    # v17.10.0.3：WBS 任务「已完成」需项目负责人/管理员审批。
    # 申请与审批结果都记在任务行上，不新增可见状态（中间态仍是“进行中”）。
    #   已完成 → done_req=''；提交申请 → done_req='待审批'；驳回 → done_req='已驳回'
    # 老库/恢复的旧备份可能缺列，每次启动幂等补齐。
    for col, ddl in (('done_req', "TEXT DEFAULT ''"),
                     ('done_req_by', "TEXT DEFAULT ''"),
                     ('done_req_at', "TEXT DEFAULT ''"),
                     ('done_req_note', "TEXT DEFAULT ''"),
                     ('done_ok_by', "TEXT DEFAULT ''"),
                     ('done_ok_at', "TEXT DEFAULT ''")):
        try:
            db.execute(f'ALTER TABLE wbs_tasks ADD COLUMN {col} {ddl}')
        except sqlite3.OperationalError:
            pass
    db.commit()


def get_schema_version():
    """返回当前 schema 版本号"""
    return _get_version(get_db())
