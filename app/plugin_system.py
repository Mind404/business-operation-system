# -*- coding: utf-8 -*-
"""
插件化基底：插件注册表 + 用户订阅 + 动态导航 + 路由守卫
v10.5.0 只保留 WBS：核心常驻（个人中心/工作台）+ 唯一业务插件 WBS（所有登录用户可用）
"""
import json
import os
import shutil
import sqlite3
import time
from datetime import datetime
from flask import g, session, current_app, redirect, url_for, request, flash, has_request_context

# ============================================================
# 插件清单
# core=1 常驻不可关；core=0 业务插件
# ============================================================
PLUGINS = [
    # --- 核心常驻 ---
    {'id': 'profile',      'name': '个人中心',         'icon': '👤', 'group': '核心', 'core': 1,
     'desc': '我的信息、我的待办、修改密码', 'endpoint': 'profile', 'nav_path': '/profile'},
    {'id': 'workbench',    'name': '我的工作台',       'icon': '📊', 'group': '核心', 'core': 1,
     'desc': '系统首页：WBS统计与快捷入口', 'endpoint': 'index', 'nav_path': '/',
     'tables': ['tasks']},

    # --- 唯一业务插件：WBS（所有登录用户可用） ---
    {'id': 'wbs',          'name': 'WBS计划管理',      'icon': '🗓️', 'group': '业务', 'core': 0,
     'desc': '项目工作分解结构：父子任务树、负责人、协作人、时间窗、交付物', 'endpoint': 'wbs.wbs_projects', 'nav_path': '/wbs',
     'tables': ['wbs_projects','wbs_tasks']},
]

# 业务插件 endpoint → plugin_id 映射（用于路由守卫）
_BIZ_ENDPOINTS = {p['endpoint']: p['id'] for p in PLUGINS if not p['core']}

# v12.10.3：已移除插件的遗留表（表名 → 原插件 id）。
# 插件从代码库删除后，其 data/<id>.db 会被归档、plugin_tables 登记会被清掉，
# 但主库里可能还留着它的业务表；这里记住它们，避免启动校验把它们当成"裸建表"报红。
_RETIRED_TABLE_OWNERS = {}

# v12.10.3：已从代码库移除的插件。升级包只覆盖不删除，旧目录会残留在 plugins/ 下被
# 目录自动发现"复活"，所以启动时主动把目录挪到 backups/retired_plugins/ 归档。
RETIRED_PLUGINS = {'quality_testing'}

# 已知的下线插件表名（老版本建过、登记可能已被上一轮清理掉，这里预置留档，
# 让主库里的遗留表能被识别归属，而不是反复提示"未走统一建表入口"）
RETIRED_PLUGIN_TABLES = {'quality_testing': ['qt_case_items', 'qt_bug_items', 'qt_run_items']}


def _retire_removed_plugin_dirs():
    """把已下线插件的残留目录移出 plugins/（不删数据，归档留档）。"""
    pdir = os.path.join(_app_dir(), 'plugins')
    moved = []
    for pid in RETIRED_PLUGINS:
        d = os.path.join(pdir, pid)
        if not os.path.isdir(d):
            continue
        try:
            dst_root = os.path.join(_app_dir(), 'backups', 'retired_plugins')
            os.makedirs(dst_root, exist_ok=True)
            dst = os.path.join(dst_root, '%s_%s' % (pid, time.strftime('%Y%m%d_%H%M%S')))
            shutil.move(d, dst)
            moved.append(pid)
        except Exception as e:
            print('[插件下线] 归档目录 %s 失败（请手动移除）: %s' % (pid, e))
    # 独立库同样要移走：备份与 AI 都按 data/*.db 目录扫描，留着会被继续备份/继续读
    dst_root = os.path.join(_app_dir(), 'backups', 'retired_plugins')
    ts = time.strftime('%Y%m%d_%H%M%S')
    for pid in RETIRED_PLUGINS:
        for suffix in ('', '-wal', '-shm'):
            f = os.path.join(_app_dir(), 'data', pid + '.db' + suffix)
            if not os.path.exists(f):
                continue
            try:
                os.makedirs(dst_root, exist_ok=True)
                shutil.move(f, os.path.join(dst_root, '%s_%s.db%s' % (pid, ts, suffix)))
                if pid not in moved:
                    moved.append(pid)
            except Exception as e:
                print('[插件下线] 归档独立库 %s 失败: %s' % (f, e))
    if moved:
        # v12.10.3：插件清单是进程内缓存的，目录移走后必须失效，
        # 否则同一次启动里 valid_ids 仍包含已下线插件，plugin_registry 里那条记录删不掉，
        # 导航会残留一个点进去 404 的"质量测试系统"入口。
        _invalidate_manifest_cache()
    if moved:
        print('[插件下线] 已归档残留插件目录/独立库：%s → backups/retired_plugins/' % '、'.join(moved))
    return moved

# v10.3.2 前缀守卫：插件子路由也纳入校验（防 URL 直连绕过）
_PLUGIN_PATH_PREFIXES = {
    'wbs': ('/wbs',),
}

# 免前缀守卫的全局路径（登录/静态/个人中心/插件中心/工作台）
_GUARD_FREE_PATHS = ('/login', '/static', '/plugins', '/profile', '/logout', '/approvals', '/', '/admin')


def _plugin_id_for_path(path):
    """按路径前缀判断归属插件（子路由直连也能拦）"""
    for pid, prefixes in _PLUGIN_PATH_PREFIXES.items():
        for pfx in prefixes:
            if path == pfx or path.startswith(pfx + '/'):
                return pid
    return None
# 免守卫路径（登录、静态、插件中心本身、个人中心、总览）
_WHITELIST_PREFIX = ('/login', '/static', '/plugins', '/profile', '/logout', '/healthz')


# ============================================================
# v12.7.0 数据隔离（方案B）：
#   内置/核心插件表留在主库；上传插件（install_type=upload）的数据表
#   落到 app/data/<插件id>.db 独立库；登记表 plugin_tables 仍在主库。
#   判定依据 = 当前请求 endpoint 前缀（blueprint 名 = 插件 id）。
# ============================================================

def _app_dir():
    """plugin_system.py 所在目录（= app/）"""
    return os.path.dirname(os.path.abspath(__file__))

_upload_ids_cache = None

def _upload_plugin_ids():
    """数据位置=独立库（db_location='own'）的插件 id 集合（独立短连接查主库，避免递归 get_db）
    v12.9.0：改按 db_location 判定，不再按 install_type —— 安装方式变化不影响数据位置。
    函数名保留以兼容历史调用点。"""
    global _upload_ids_cache
    if _upload_ids_cache is None:
        try:
            con = sqlite3.connect(current_app.config['DATABASE'], timeout=3.0)
            try:
                _upload_ids_cache = {r[0] for r in con.execute(
                    "SELECT id FROM plugin_registry WHERE db_location='own'").fetchall()}
            except sqlite3.OperationalError:
                # 迁移尚未执行（老库首启中途）：退回历史判定，保证可用
                _upload_ids_cache = {r[0] for r in con.execute(
                    "SELECT id FROM plugin_registry WHERE install_type='upload'").fetchall()}
            con.close()
        except Exception:
            _upload_ids_cache = set()
    return _upload_ids_cache

def _invalidate_upload_cache():
    global _upload_ids_cache
    _upload_ids_cache = None

def _plugin_db_path(plugin_id):
    """数据位置=自有库（own）→ app/data/<id>.db；主库（main）/未登记 → None（主库）
    v12.9.0：位置由 plugin_registry.db_location 决定，与安装方式解耦。"""
    if not plugin_id or plugin_id not in _upload_plugin_ids():
        return None
    return os.path.join(_app_dir(), 'data', plugin_id + '.db')


def plugin_db_location(plugin_id):
    """插件数据位置：'main' / 'own' / 'none'（未登记）。用于管理页展示与告警，禁用时不抛异常。"""
    try:
        db = _main_db()
        row = db.execute('SELECT db_location FROM plugin_registry WHERE id=?', (plugin_id,)).fetchone()
        if not row:
            return 'none'
        loc = (row['db_location'] or '').strip()
        if loc in ('main', 'own'):
            return loc
        row2 = db.execute('SELECT install_type FROM plugin_registry WHERE id=?', (plugin_id,)).fetchone()
        return 'own' if (row2 and row2['install_type'] == 'upload') else 'main'
    except Exception:
        return 'none'


def _archive_location(plugin_id):
    """读取卸载时留下的位置档案（没有则返回 None）"""
    try:
        row = _main_db().execute('SELECT db_location FROM plugin_db_archive WHERE plugin_id=?',
                                 (plugin_id,)).fetchone()
        return row['db_location'] if row else None
    except Exception:
        return None


def _archive_plugin_location(plugin_id, location):
    """卸载前留档：保证重装或内置化后数据位置不漂移"""
    if not plugin_id or location not in ('main', 'own'):
        return
    try:
        db = _main_db()
        db.execute("INSERT INTO plugin_db_archive (plugin_id, db_location) VALUES (?,?) "
                   "ON CONFLICT(plugin_id) DO UPDATE SET db_location=excluded.db_location, "
                   "noted_at=datetime('now','localtime')", (plugin_id, location))
        db.commit()
    except Exception as e:
        print(f'[插件] 位置档案写入失败 {plugin_id}: {e}')

def _endpoint_plugin_id():
    """当前请求所属插件 id（endpoint 前缀 = blueprint 名 = 插件 id）；非请求上下文返回 None"""
    if not has_request_context():
        return None
    ep = getattr(request, 'endpoint', None) or ''
    return ep.split('.')[0] if '.' in ep else None

def _main_db():
    """平台主库连接（系统表 / 登记表 plugin_tables / 内置插件数据）"""
    if 'db' not in g:
        g.db = sqlite3.connect(current_app.config['DATABASE'], timeout=5.0)
        g.db.row_factory = sqlite3.Row
        g.db.execute('PRAGMA foreign_keys = ON')
        g.db.execute('PRAGMA journal_mode = WAL')
        g.db.execute('PRAGMA busy_timeout = 5000')
    return g.db

def _db_for_plugin_id(plugin_id):
    """按插件返回连接：upload → 独立库 data/<id>.db（不存在自动建）；其余 → 主库
    注意：g 只支持属性式存取（g.db），不支持 g['key']= 赋值"""
    pdb = _plugin_db_path(plugin_id)
    if pdb is None:
        return _main_db()
    os.makedirs(os.path.dirname(pdb), exist_ok=True)
    key = 'pdb_' + plugin_id
    conn = getattr(g, key, None)
    if conn is None:
        conn = sqlite3.connect(pdb, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('PRAGMA busy_timeout = 5000')
        setattr(g, key, conn)
    return conn

def get_db():
    """当前请求的数据库连接：上传插件的请求自动路由到其独立库，其余走主库"""
    return _db_for_plugin_id(_endpoint_plugin_id())


def init_plugin_tables():
    """建表并注册插件（幂等）。每个插件自己管自己的表。"""
    _retire_removed_plugin_dirs()
    from db_migrations import init_core_tables, init_wbs_tables, run_migrations
    db = get_db()
    # 核心表（用户、插件注册、订阅、版本记录）
    init_core_tables()
    # WBS 业务表
    init_wbs_tables()
    # 跑增量迁移
    run_migrations()
    # 注册插件清单（UPSERT：新库插入，旧库已有行刷新 desc/tables，保证表清单登记生效）
    # 注意：不更新 enabled/install_type，避免覆盖平台管理员的手动启停状态
    for p in PLUGINS:
        # v12.9.0 位置锁定：有卸载档案按档案，否则内置插件=主库（ON CONFLICT 不覆盖已锁定位置）
        loc = _archive_location(p['id']) or 'main'
        db.execute('''INSERT INTO plugin_registry
            (id, name, icon, grp, core, description, endpoint, tables, db_location) VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, icon=excluded.icon, grp=excluded.grp, core=excluded.core,
                description=excluded.description, endpoint=excluded.endpoint, tables=excluded.tables''',
            (p['id'], p['name'], p['icon'], p['group'], p['core'], p['desc'], p['endpoint'],
             json.dumps(p.get('tables', []), ensure_ascii=False), loc))
    # v12.1.0 目录自动发现：扫描 plugins/ 下带 manifest+blueprint 的插件，未登记则登记（放目录即注册）
    for pid, man in _manifest_map().items():
        if pid in [p['id'] for p in PLUGINS]:
            continue
        loc = _archive_location(pid) or 'main'
        db.execute('''INSERT INTO plugin_registry
            (id, name, icon, grp, core, description, endpoint, tables, enabled, install_type, db_location)
            VALUES (?,?,?,?,?,?,?,?,1,'builtin',?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, icon=excluded.icon, grp=excluded.grp, core=excluded.core,
                description=excluded.description, endpoint=excluded.endpoint,
                tables=excluded.tables''',
            (man.get('id', pid), man.get('name', pid), man.get('icon', '🧩'),
             man.get('group', '业务'), 1 if man.get('core') else 0,
             man.get('description', ''), man.get('endpoint', ''),
             json.dumps(man.get('tables', []), ensure_ascii=False), loc))
    # v10.5.0：清理已下线的注册与订阅记录（静态表+目录中都不存在的插件，如已卸载/删除的插件包）
    static_ids = [p['id'] for p in PLUGINS]
    manifest_ids = list(_manifest_map().keys())
    valid_ids = [i for i in dict.fromkeys(static_ids + manifest_ids) if i not in RETIRED_PLUGINS]
    placeholders = ','.join('?' * len(valid_ids))
    db.execute(f'DELETE FROM plugin_registry WHERE id NOT IN ({placeholders})', valid_ids)
    db.execute(f'DELETE FROM user_plugins WHERE plugin_id NOT IN ({placeholders})', valid_ids)

    # v12.10.3：插件从代码库移除后，清掉它的表登记并把独立库归档，避免启动时反复报"表没建"
    _RETIRED_TABLE_OWNERS.clear()
    try:
        db.execute('''CREATE TABLE IF NOT EXISTS plugin_retired_tables (
            plugin_id TEXT, table_name TEXT, retired_at TEXT,
            PRIMARY KEY (plugin_id, table_name)
        )''')
        # 先把历史已下线表读回来（跨重启保留，避免遗留表被当成"裸建表"反复提示）
        for r in db.execute('SELECT plugin_id, table_name FROM plugin_retired_tables').fetchall():
            _RETIRED_TABLE_OWNERS[r['table_name']] = r['plugin_id']
        for pid, tabs in RETIRED_PLUGIN_TABLES.items():
            for t in tabs:
                db.execute('INSERT OR IGNORE INTO plugin_retired_tables '
                           '(plugin_id, table_name, retired_at) VALUES (?,?,?)',
                           (pid, t, datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
                _RETIRED_TABLE_OWNERS[t] = pid
        retired_rows = db.execute('SELECT plugin_id, actual_name FROM plugin_tables').fetchall()
        retired_ids = sorted({r['plugin_id'] for r in retired_rows if r['plugin_id'] not in valid_ids})
        for r in retired_rows:
            if r['plugin_id'] in retired_ids:
                _RETIRED_TABLE_OWNERS[r['actual_name']] = r['plugin_id']
        if retired_ids:
            for pid in retired_ids:
                # 先把表名留档，再删登记：主库里的遗留表仍能被识别为"已移除插件"
                for r in retired_rows:
                    if r['plugin_id'] == pid:
                        db.execute('INSERT OR IGNORE INTO plugin_retired_tables '
                                   '(plugin_id, table_name, retired_at) VALUES (?,?,?)',
                                   (pid, r['actual_name'], datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
                        _RETIRED_TABLE_OWNERS[r['actual_name']] = pid
                db.execute('DELETE FROM plugin_tables WHERE plugin_id=?', (pid,))
                db.execute('DELETE FROM user_plugins WHERE plugin_id=?', (pid,))
                # 独立库不删数据，移到 backups/retired_plugins/ 留档（需要时可直接拷回）
                own = os.path.join(_app_dir(), 'data', pid + '.db')
                if os.path.exists(own):
                    try:
                        dst_dir = os.path.join(_app_dir(), 'backups', 'retired_plugins')
                        os.makedirs(dst_dir, exist_ok=True)
                        dst = os.path.join(dst_dir, '%s_%s.db' % (pid, time.strftime('%Y%m%d_%H%M%S')))
                        shutil.copy2(own, dst)
                    except Exception as e:
                        print('[插件清理] 归档 %s 数据失败（不影响启动）: %s' % (pid, e))
            print('[插件清理] 已移除插件：%s（表登记已清理，独立库已归档到 backups/retired_plugins）'
                  % '、'.join(retired_ids))
    except Exception as e:
        print('[插件清理] 清理已移除插件失败（不影响启动）: %s' % e)
    db.commit()
    # v12.7.10.2 导航排序初始化：首次升级按原有顺序落库，之后保证新插件追加到末尾
    _init_sort_orders(db)
    _invalidate_upload_cache()  # v12.7.0：registry 可能已变化，失效 upload ids 缓存


def _init_sort_orders(db):
    """为 plugin_registry 补默认 sort_order（幂等）。

    - 升级首次：按静态清单顺序 + 目录发现顺序，依次 10/20/30...
    - 之后新装插件：追加到当前最大值 +10，避免插队到最前面
    """
    try:
        rows = db.execute('SELECT id, sort_order FROM plugin_registry').fetchall()
        orders = {r['id']: (r['sort_order'] or 0) for r in rows}
        max_o = max(orders.values()) if orders else 0
        zero_ids = [pid for pid, o in orders.items() if o == 0]
        if not zero_ids:
            return
        if max_o == 0:
            # 首次升级：还原“升级前”的显示顺序
            seq = 0
            static_ids = set()
            for p in PLUGINS:
                static_ids.add(p['id'])
                if p['id'] in orders:
                    seq += 10
                    db.execute('UPDATE plugin_registry SET sort_order=? WHERE id=?', (seq, p['id']))
            for pid in _manifest_map().keys():
                if pid in orders and pid not in static_ids and orders[pid] == 0:
                    seq += 10
                    db.execute('UPDATE plugin_registry SET sort_order=? WHERE id=?', (seq, pid))
        else:
            for pid in zero_ids:
                max_o += 10
                db.execute('UPDATE plugin_registry SET sort_order=? WHERE id=?', (max_o, pid))
        db.commit()
    except Exception as e:
        print(f'[导航排序] 初始化失败（不影响使用）: {e}')


def _sort_orders():
    """当前各插件排序值"""
    try:
        db = _main_db()  # v12.7.10.3：系统表只在主库
        return {r['id']: (r['sort_order'] or 0)
                for r in db.execute('SELECT id, sort_order FROM plugin_registry').fetchall()}
    except Exception:
        return {}


def reorder_plugins(order_ids):
    """保存导航顺序（平台管理员拖拽后调用）。按传入顺序写 10/20/30..."""
    db = get_db()
    changed = 0
    for idx, pid in enumerate(order_ids):
        if not pid:
            continue
        cur = db.execute('SELECT id FROM plugin_registry WHERE id=?', (pid,)).fetchone()
        if not cur:
            continue
        db.execute('UPDATE plugin_registry SET sort_order=? WHERE id=?', ((idx + 1) * 10, pid))
        changed += 1
    db.commit()
    return changed


def get_user_plugin_ids(user_id):
    """返回用户订阅的业务插件id集合；首次使用只给核心，不自动订阅任何业务插件。"""
    db = _main_db()  # v12.7.10.3：系统表只在主库
    rows = db.execute('SELECT plugin_id FROM user_plugins WHERE user_id=?', (user_id,)).fetchall()
    return {r['plugin_id'] for r in rows}


def inject_nav_context():
    """注入模板导航：核心常驻 + 业务插件（仅启用可见）+ 系统管理入口由 base.html 按角色渲染"""
    user_id = session.get('user_id')
    if not user_id:
        return {'nav_core': [], 'nav_biz': [], 'nav_all_plugins': PLUGINS, 'user_subscribed': set()}
    registered = set(current_app.view_functions.keys())
    # v12.7.10.2：一次查询同时拿到“启用状态 + 排序值”，导航渲染每请求只查 1 次库
    try:
        db = _main_db()  # v12.7.10.3：系统表只在主库，否则上传插件页导航注入必失败
        rows = db.execute('SELECT id, enabled, sort_order FROM plugin_registry').fetchall()
        enabled_ids = {r['id'] for r in rows if r['enabled']}
        orders = {r['id']: (r['sort_order'] or 0) for r in rows}
    except Exception:
        enabled_ids, orders = _enabled_ids(), _sort_orders()
    available = [p for p in PLUGINS if p['endpoint'] in registered and p['id'] in enabled_ids]
    core_plugins = [p for p in available if p['core'] and p['id'] != 'profile']  # v12.4.4 合并：个人中心并入工作台，导航只留工作台
    # 业务插件：静态表（wbs）+ 目录自动发现的新插件（启用的）
    biz_plugins = [p for p in available if not p['core']]
    for pid, man in _manifest_map().items():
        if pid not in enabled_ids:
            continue
        if pid in [p['id'] for p in core_plugins] or pid in [p['id'] for p in biz_plugins]:
            continue
        ep = (man.get('endpoint') or '').strip()
        if not ep:
            # 兼容只声明 menu 的插件：取第一条菜单的 endpoint
            menu = man.get('menu') or []
            if isinstance(menu, list) and menu and isinstance(menu[0], dict):
                ep = (menu[0].get('endpoint') or '').strip()
        if ep not in registered:
            continue
        # v12.7.10.2：外部插件字段缺失/异常时的兜底，避免导航出现空白项或异常
        name = (man.get('name') or '').strip() or pid
        icon = (man.get('icon') or '').strip() or '🧩'
        group = (man.get('group') or '').strip() or '业务'
        nav_path = man.get('url_prefix') or man.get('nav_path') or ('/' + pid)
        if isinstance(nav_path, (list, tuple)):
            nav_path = nav_path[0] if nav_path else ('/' + pid)
        nav_path = str(nav_path).strip() or ('/' + pid)
        item = {
            'id': pid, 'name': name, 'icon': icon,
            'group': group, 'core': 1 if man.get('core') else 0, 'desc': man.get('description', ''),
            'endpoint': ep, 'nav_path': nav_path,
            # v12.10.0：shell=继承平台 base（只交内容）；embed=iframe 自治（插件自带导航/分页）
            'ui_mode': str(man.get('ui_mode') or 'shell').lower(),
        }
        # 外部插件声明 core=True 时进核心常驻区，否则进业务区
        (core_plugins if man.get('core') else biz_plugins).append(item)
    # v12.7.10.2：按平台管理员设定的顺序排序（未设置则排在末尾，保持稳定）
    core_plugins.sort(key=lambda p: (orders.get(p['id'], 10 ** 9), p['id']))
    biz_plugins.sort(key=lambda p: (orders.get(p['id'], 10 ** 9), p['id']))
    return {'nav_core': core_plugins, 'nav_biz': biz_plugins,
            'nav_all_plugins': available, 'user_subscribed': set()}


def get_plugin_load_errors():
    """返回启动时加载失败的外部插件 {目录名: 错误原因}，供插件管理页提示"""
    try:
        _manifest_map()  # 触发一次扫描，确保错误表是最新的
        from plugins import LOAD_ERRORS
        return dict(LOAD_ERRORS)
    except Exception:
        return {}


def _plugin_enabled(pid):
    """读取插件启用状态（缺省视为启用）

    v12.7.10.3：改用主库独立短连接。
    上传插件的请求内 get_db() 会路由到 app/data/<插件id>.db（该库没有
    plugin_registry 表），原实现异常后兜底 True，导致「停用上传插件后仍能
    直连访问」。此处与 _upload_plugin_ids() 一致，直接读主库。
    """
    try:
        con = sqlite3.connect(current_app.config['DATABASE'], timeout=3.0)
        con.row_factory = sqlite3.Row
        try:
            row = con.execute('SELECT enabled FROM plugin_registry WHERE id=?', (pid,)).fetchone()
        finally:
            con.close()
        return True if row is None else bool(row['enabled'])
    except Exception:
        return True


_manifest_prefix_cache = {}


def _manifest_prefix_plugin(path):
    """按 manifest.url_prefix 兜底识别上传/发现的新插件路径归属"""
    if not _manifest_prefix_cache:
        for pid, man in _manifest_map().items():
            up = man.get('url_prefix')
            if not up:
                continue
            for pfx in (up if isinstance(up, (list, tuple)) else [up]):
                _manifest_prefix_cache.setdefault(str(pfx), pid)
    for pfx, pid in _manifest_prefix_cache.items():
        if path == pfx or path.startswith(pfx + '/'):
            return pid
    return None


# v12.2.0 平台层角色拦截：插件 manifest 声明 min_role 时按路径前缀映射角色等级
_ROLE_LEVEL = {'platform_admin': 3, 'admin': 2, 'user': 1}
_min_role_prefix_cache = {}


def _min_role_for_path(path):
    """返回命中路径前缀所声明的最低角色；未声明返回 None（不拦截）"""
    if not _min_role_prefix_cache:
        for pid, man in _manifest_map().items():
            mr = man.get('min_role')
            if not mr or mr not in _ROLE_LEVEL:
                continue
            up = man.get('url_prefix')
            if not up:
                continue
            for pfx in (up if isinstance(up, (list, tuple)) else [up]):
                _min_role_prefix_cache.setdefault(str(pfx), mr)
    for pfx, mr in _min_role_prefix_cache.items():
        if path == pfx or path.startswith(pfx + '/'):
            return mr
    return None


def register_plugin_guard(app):
    """路由守卫（v12.1.0）：登录校验 + 平台级停用拦截；业务插件的操作权限由插件内部按角色校验
    v12.2.0：新增 manifest.min_role 平台层角色拦截（可选，不声明则不拦截）"""
    @app.before_request
    def _guard():
        if request.path.startswith(_WHITELIST_PREFIX):
            return None
        # 静态资源、核心路由等放行
        ep = request.endpoint
        if not ep or ep in ('static', 'plugin_center', 'toggle_plugin', 'profile',
                            'login', 'logout', 'index', 'logs', 'api_stats', 'api_global_search') \
                            or (ep or '').endswith('.static'):
            return None
        # 前缀守卫兜底——子路由（URL 直连）也按路径判归属
        for free in _GUARD_FREE_PATHS:
            if request.path == free or request.path.startswith(free + '/'):
                return None
        # 该 endpoint 属于某个业务插件？
        pid = _BIZ_ENDPOINTS.get(ep)
        if not pid:
            pid = _plugin_id_for_path(request.path)
        if not pid:
            pid = _manifest_prefix_plugin(request.path)
        if not pid:
            return None
        # 核心常驻插件放行（不可停用）
        core_ids = {p['id'] for p in PLUGINS if p['core']}
        if pid in core_ids:
            return None
        # v12.1.0 平台级停用拦截
        if not _plugin_enabled(pid):
            flash(f'插件「{pid}」已被平台停用', 'error')
            return redirect(url_for('index'))
        # 登录校验
        user_id = session.get('user_id')
        if not user_id:
            return redirect(url_for('login'))
        # v12.2.0 平台层角色拦截：插件 manifest 声明 min_role 时按角色等级校验
        need_role = _min_role_for_path(request.path)
        if need_role:
            role = session.get('user_role', '')
            if _ROLE_LEVEL.get(role, 0) < _ROLE_LEVEL.get(need_role, 1):
                role_name = {'platform_admin': '平台管理员', 'admin': '管理员', 'user': '普通用户'}.get(need_role, need_role)
                flash(f'无权限：该模块需要「{role_name}」及以上角色', 'error')
                return redirect(url_for('index'))
        return None


def log_operation(module, action, detail, operator='系统'):
    """统一操作日志入口（全系统共用，失败静默不影响业务）"""
    try:
        db = get_db()
        db.execute('INSERT INTO operation_logs (module, action, detail, operator) VALUES (?,?,?,?)',
                   (module, action, detail, operator))
        db.commit()
    except Exception:
        pass


def submit_approval(plugin_id, record_type, record_id, requester_id, action, payload=None):
    """提交审批申请（方案A统一审批表；WBS 暂保持自身审批流程）"""
    db = get_db()
    cur = db.execute(
        'INSERT INTO approval_requests (plugin_id, record_type, record_id, requester_id, action, payload) '
        'VALUES (?,?,?,?,?,?)',
        (plugin_id, record_type, record_id, requester_id, action,
         json.dumps(payload, ensure_ascii=False) if payload else None))
    db.commit()
    return cur.lastrowid


def review_approval(req_id, reviewer_id, approve, comment=''):
    """审批统一入口：approve=True 通过 / False 驳回"""
    db = get_db()
    row = db.execute('SELECT * FROM approval_requests WHERE id=?', (req_id,)).fetchone()
    if not row or row['status'] != '待审批':
        return False, '审批申请不存在或已处理'
    status = '已通过' if approve else '已驳回'
    db.execute('UPDATE approval_requests SET status=?, reviewer_id=?, review_comment=?, reviewed_at=? WHERE id=?',
               (status, reviewer_id, comment, datetime.now().strftime('%Y-%m-%d %H:%M:%S'), req_id))
    db.commit()
    log_operation(row['plugin_id'], '审批', f"#{req_id} {row['record_type']} → {status}{('：'+comment) if comment else ''}", '')
    return True, status


def toggle_plugin(user_id, plugin_id):
    """订阅/取消订阅切换。核心插件不可取消。"""
    db = _main_db()  # v12.7.10.3：系统表只在主库
    p = db.execute('SELECT * FROM plugin_registry WHERE id=?', (plugin_id,)).fetchone()
    if not p:
        return False, '插件不存在'
    if p['core']:
        return False, '核心插件不可取消订阅'
    existing = db.execute('SELECT 1 FROM user_plugins WHERE user_id=? AND plugin_id=?',
                          (user_id, plugin_id)).fetchone()
    if existing:
        db.execute('DELETE FROM user_plugins WHERE user_id=? AND plugin_id=?', (user_id, plugin_id))
        msg = f'已取消订阅 {p["name"]}'
        log_operation('插件中心', '取消订阅', f'用户#{user_id} 取消订阅 {p["name"]}')
    else:
        db.execute('INSERT INTO user_plugins (user_id, plugin_id, subscribed_at) VALUES (?,?,?)',
                   (user_id, plugin_id, datetime.now().strftime('%Y-%m-%d %H:%M')))
        msg = f'已订阅 {p["name"]}'
        log_operation('插件中心', '订阅', f'用户#{user_id} 订阅 {p["name"]}')
    db.commit()
    return True, msg


# ============================================================
# v12.1.0 插件管理（平台管理员）：目录发现 / 启停 / 上传安装 / 卸载
# ============================================================
def _registry_rows():
    db = _main_db()  # v12.7.10.3：系统表只在主库
    return {r['id']: r for r in db.execute('SELECT * FROM plugin_registry').fetchall()}


_manifest_cache = None


def _manifest_map():
    """扫描 plugins/ 目录，返回 {plugin_id: manifest}（惰性导入避免循环依赖）。

    v12.5.28 性能修复：结果进程内缓存。原实现每次调用都做 pkgutil 目录扫描+模块导入，
    模板渲染时 inject_nav_context 每请求触发，高并发下成为主要瓶颈（100并发 P50≈3.9s）。
    插件上传/卸载/安装后调用 _invalidate_manifest_cache() 失效。
    """
    global _manifest_cache
    if _manifest_cache is None:
        try:
            from plugins import discover_plugins
            _manifest_cache = {mid: mod.manifest for mid, mod in discover_plugins()}
        except Exception:
            _manifest_cache = {}
    return _manifest_cache


def _invalidate_manifest_cache():
    """插件清单变更（上传/卸载/安装）后调用，使 _manifest_map 缓存失效"""
    global _manifest_cache
    _manifest_cache = None


def _enabled_ids():
    db = _main_db()  # v12.7.10.3：系统表只在主库
    rows = db.execute('SELECT id, enabled FROM plugin_registry').fetchall()
    return {r['id'] for r in rows if r['enabled']}


def get_plugins_admin():
    """平台管理员插件管理视图：静态清单 + 目录发现的新插件，合并启停状态与表登记"""
    rows = _registry_rows()
    merged = {}
    for p in PLUGINS:
        item = dict(p)
        item['tables'] = p.get('tables', [])
        merged[p['id']] = item
    for pid, man in _manifest_map().items():
        if pid in merged:
            continue
        merged[pid] = {
            'id': man.get('id', pid), 'name': man.get('name', pid), 'icon': man.get('icon', '🧩'),
            'group': man.get('group', '业务'), 'core': 1 if man.get('core') else 0,
            'desc': man.get('description', ''), 'endpoint': man.get('endpoint', ''),
            'nav_path': man.get('url_prefix', man.get('nav_path', '/' + pid)),
            'tables': man.get('tables', []),
        }
    out = []
    for pid, p in merged.items():
        row = rows.get(pid)
        item = dict(p)
        item['registered'] = bool(row)
        item['install_type'] = row['install_type'] if row and row['install_type'] else 'builtin'
        item['enabled'] = bool(row['enabled']) if row else True
        # v12.9.0 数据位置（main / own / none）：管理页展示，避免运维靠记忆判断“表在哪”
        item['db_location'] = plugin_db_location(pid)
        # v12.9.0 托管标记：未声明 db_version 的插件允许安装，但标“未托管”，便于后续迁移排查
        item['db_version'] = str(item.get('db_version') or item.get('version') or '')
        # v12.4.5 表登记：该插件在 plugin_tables 中的 逻辑名→实际名 映射
        item['table_map'] = []
        try:
            db = get_db()
            for r in db.execute('SELECT logical_name, actual_name FROM plugin_tables '
                                'WHERE plugin_id=? ORDER BY logical_name', (pid,)).fetchall():
                item['table_map'].append({'logical': r['logical_name'], 'actual': r['actual_name']})
        except Exception:
            pass
        out.append(item)
    return sorted(out, key=lambda x: (0 if x.get('core') else 1, x['id']))


def set_plugin_enabled(plugin_id, enabled):
    """平台级启用/停用插件。核心插件不可停用。"""
    row = _registry_rows().get(plugin_id)
    if row and row['core']:
        return False, '核心插件不可停用'
    db = get_db()
    db.execute('UPDATE plugin_registry SET enabled=? WHERE id=?', (1 if enabled else 0, plugin_id))
    db.commit()
    log_operation('插件管理', '启用' if enabled else '停用', f'插件 {plugin_id}')
    return True, ('已启用' if enabled else '已停用')


def uninstall_plugin(plugin_id):
    """卸载插件：仅限上传安装的插件（install_type=upload）。停用 + 删除插件包目录，数据表保留不动。"""
    row = _registry_rows().get(plugin_id)
    if not row:
        return False, '插件未登记'
    if row['core']:
        return False, '核心插件不可卸载'
    if row['install_type'] != 'upload':
        return False, '内置插件不可卸载（仅管理页上传安装的插件可卸载）'
    db = get_db()
    # v12.9.0 卸载前留档位置：重装或改为内置后，数据仍落在原来的库，不会“看起来数据没了”
    _archive_plugin_location(plugin_id, plugin_db_location(plugin_id))
    db.execute('UPDATE plugin_registry SET enabled=0 WHERE id=?', (plugin_id,))
    db.execute('DELETE FROM user_plugins WHERE plugin_id=?', (plugin_id,))
    db.execute('DELETE FROM plugin_registry WHERE id=?', (plugin_id,))
    db.commit()
    import os, shutil
    target = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'plugins', plugin_id)
    if os.path.isdir(target) and not plugin_id.startswith('_'):
        shutil.rmtree(target, ignore_errors=True)
    log_operation('插件管理', '卸载', f'插件 {plugin_id}（数据表保留）')
    # 清理插件路径归属缓存，避免残留前缀误判
    for k in [k for k, v in _manifest_prefix_cache.items() if v == plugin_id]:
        _manifest_prefix_cache.pop(k, None)
    _invalidate_manifest_cache()  # v12.5.28 性能修复：目录已变，失效 manifest 缓存
    _invalidate_upload_cache()  # v12.7.0：上传/卸载改变 upload 集合，失效独立库路由缓存
    return True, f'插件 {plugin_id} 已卸载（业务数据表保留）。重启系统后彻底移除。'


def register_uploaded_plugin(plugin_id, manifest, blueprint=None):
    """上传安装后登记：写入 registry（install_type=upload）+ 即时注册蓝图 + 更新守卫缓存"""
    db = get_db()
    # v12.9.0 位置锁定：有卸载档案按档案，否则上传安装=自有库；ON CONFLICT 不覆盖已锁定位置
    loc = _archive_location(plugin_id) or 'own'
    db.execute('''INSERT INTO plugin_registry
        (id, name, icon, grp, core, description, endpoint, tables, enabled, install_type, db_location)
        VALUES (?,?,?,?,?,?,?,?,1,'upload',?)
        ON CONFLICT(id) DO UPDATE SET
            name=excluded.name, icon=excluded.icon, grp=excluded.grp, core=excluded.core,
            description=excluded.description, endpoint=excluded.endpoint, tables=excluded.tables,
            enabled=1, install_type='upload' ''',
        (plugin_id, manifest.get('name', plugin_id), manifest.get('icon', '🧩'),
         manifest.get('group', '业务'), 1 if manifest.get('core') else 0,
         manifest.get('description', ''), manifest.get('endpoint', ''),
         json.dumps(manifest.get('tables', []), ensure_ascii=False), loc))
    db.commit()
    # 即时注册蓝图（若当前 app 已有）
    try:
        from flask import current_app
        if blueprint is not None and plugin_id not in current_app.blueprints:
            current_app.register_blueprint(blueprint)
    except Exception as e:
        print(f'[插件管理] 即时注册蓝图失败（{plugin_id}）: {e}')
    # 更新守卫前缀缓存
    up = manifest.get('url_prefix')
    if up:
        for pfx in (up if isinstance(up, (list, tuple)) else [up]):
            _manifest_prefix_cache.setdefault(str(pfx), plugin_id)
    _invalidate_manifest_cache()  # v12.5.28 性能修复：目录已变，失效 manifest 缓存
    _invalidate_upload_cache()  # v12.7.0：上传/卸载改变 upload 集合，失效独立库路由缓存
    return True


# ============================================================
# v12.4.5 插件表管理：统一建表入口 + 表名分配 + 一致性校验
# 目标：名字相近的插件分散开发也不会撞表；插件表名不写死，统一走平台 API 取实际名
# ============================================================

# 存量（v12.4.5 之前已存在）平台业务表前缀——白名单豁免，不提示未登记
_LEGACY_TABLE_PREFIXES = ('wbs_', 'reqcollect_', 'test_', 'ai_', 'production_', 'bug_',
                          'delivery_', 'device_', 'gantt_', 'material_', 'ota_', 'tech_',
                          'version_', 'approval_', 'bom_', 'contract_', 'defect_', 'dev_',
                          'milestone_', 'quality_', 'requirement_', 'requisition_', 'revenue_',
                          'software_', 'timeline_', 'warehouse_')
# 平台系统表（非插件业务表）
_PLATFORM_SYSTEM_TABLES = {'schema_version', 'plugin_registry', 'plugin_tables',
                           'user_plugins', 'operation_logs', 'ai_providers',
                           'ai_chat_logs', 'approval_requests',
                           # v12.7.10.6：单点登录/双超时引入的会话表，平台自建（db_migrations.py），
                           # 之前漏登记 → 启动一致性校验把它误判成“插件裸建表”，在插件管理页红框报错
                           'user_sessions',
                           # v12.9.0：插件数据位置档案（卸载后位置不漂移），平台自建
                           'plugin_db_archive',
                           # v12.9.0 需求二：AI 分块续读游标（ai_routes 建表），平台内部状态表
                           'ai_analysis_cursor',
                           # v12.10.3：已移除插件的表留档（平台自建），用于识别遗留表归属
                           'plugin_retired_tables'}
# 平台早期无前缀遗留业务表（白名单豁免；v12.4.8 已删除 42 张 8 模块时代业务表，
# 仅剩 users/tasks 两张核心在用：登录与工作台待办）
_PLATFORM_LEGACY_TABLES = {'users', 'tasks'}


def _allocate_table_name(db, desired_name):
    """撞名自动分配：desired_name 已被占用时生成 desired_name_2 / _3 …（全局唯一）"""
    candidate = desired_name
    n = 1
    while True:
        hit = db.execute('SELECT 1 FROM plugin_tables WHERE actual_name=?', (candidate,)).fetchone()
        if not hit:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                (candidate,)).fetchone()
            if not exists:
                return candidate
        n += 1
        candidate = f'{desired_name}_{n}'


def _split_sql(script):
    """把多语句脚本切成单条语句（按 sqlite3.complete_statement 判断，
    避免按分号硬切破坏字符串字面量或触发器 BEGIN...END 体）。"""
    out, buf = [], ''
    for line in (script or '').splitlines(True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                out.append(buf.strip())
            buf = ''
    if buf.strip():
        out.append(buf.strip())
    return out


def _ddl_columns(ddl):
    """在内存库执行 DDL，取出各表的完整列定义（供「升级加列」对比用）。
    用一次性内存库解析，避免手写 SQL 解析器漏掉 DECIMAL(10,2)、CHECK 等写法。"""
    mem = sqlite3.connect(':memory:')
    try:
        mem.executescript(ddl)
        out = {}
        for (tname,) in mem.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
            out[tname] = mem.execute(f'PRAGMA table_info("{tname}")').fetchall()
        return out
    finally:
        mem.close()


def _ensure_table_columns(conn, table, cols):
    """v12.7.10.9 升级加列自动迁移：CREATE TABLE IF NOT EXISTS 对已存在的表不会补列，
    插件新版本加字段后老用户一保存就报 no column named xxx。
    这里只做保守的「补缺失列」：不改类型、不删列、不动主键。"""
    try:
        existing = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
    except Exception:
        return []
    if not existing:
        return []
    added = []
    for _cid, name, ctype, notnull, dflt, pk in cols:
        if name in existing or pk:
            continue
        ctype = (ctype or 'TEXT')
        clause = f'"{name}" {ctype}'
        if dflt is not None:
            clause += f' DEFAULT {dflt}'
        elif notnull:
            up = ctype.upper()
            clause += " DEFAULT ''" if ('CHAR' in up or 'TEXT' in up or 'CLOB' in up) else ' DEFAULT 0'
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN {clause}')
        added.append(name)
    if added:
        conn.commit()
    return added


def create_plugin_table(plugin_id, desired_name, ddl, register_only=False):
    """统一建表入口（v12.4.5，插件必须通过本入口建表）：
    - 前缀校验：表名必须带业务前缀（形如 xxx_items），禁止裸表名；建议使用「插件id_」前缀（天然隔离）
    - 占用检查：同一表名被其他插件登记占用 → 自动分配 {name}_2/_3 后缀（插件无需反复改名）
    - 登记：写入 plugin_tables（plugin_id, logical_name=desired_name, actual_name=实际名）
    - 建表：DDL 中表名替换为实际名后执行（请写 CREATE TABLE IF NOT EXISTS 保证幂等）
    - 重装/重复调用：同一插件同一逻辑名 → 沿用已登记实际名，不重新分配（数据不丢）
    返回实际表名 actual_name（插件读写时统一通过 get_table_name() 获取）。
    """
    if '_' not in desired_name or desired_name.startswith('_') or desired_name.endswith('_'):
        raise ValueError(f'表名「{desired_name}」必须带业务前缀（如 {plugin_id}_items），'
                         f'禁止使用裸表名，请走平台统一建表入口 create_plugin_table()')
    main = _main_db()                       # 登记库（始终主库）
    target = _db_for_plugin_id(plugin_id)   # 建表目标库：upload → 独立库；内置 → 主库
    # 重装/重复调用：同一插件同一逻辑名 → 沿用已分配名（防表名漂移丢数据）
    row = main.execute('SELECT actual_name FROM plugin_tables WHERE plugin_id=? AND logical_name=?',
                       (plugin_id, desired_name)).fetchone()
    if row:
        actual = row['actual_name']
    else:
        hit = main.execute('SELECT plugin_id FROM plugin_tables WHERE actual_name=?',
                           (desired_name,)).fetchone()
        if hit and hit['plugin_id'] != plugin_id:
            actual = _allocate_table_name(main, desired_name)   # 被其他插件占用 → 自动分配
        else:
            actual = desired_name                              # 空闲或存量裸表 → 沿用并补登记
        main.execute('INSERT INTO plugin_tables (plugin_id, logical_name, actual_name) VALUES (?,?,?)',
                     (plugin_id, desired_name, actual))
        main.commit()
    # 执行 DDL（表名替换为实际名；IF NOT EXISTS 幂等；register_only 只登记不建表）
    # v12.5.39：改用 executescript，支持 CREATE TABLE + CREATE INDEX 等多语句 DDL（单条同样兼容）
    # v12.6.9：DDL 失败时回滚本次新建的登记行，避免失败安装残留脏登记（plugin_tables 与实际物理表不一致）
    # v12.7.0：DDL 目标库按插件路由（upload → 独立库），登记仍在主库
    inserted = False
    if ddl and not register_only:
        ddl_full = ddl.replace(desired_name, actual)
        try:
            # v12.7.10.9：分三步执行——①建表 ②给老表补列 ③建索引/触发器。
            # 不能直接 executescript：老表缺新列时，CREATE INDEX 会先报 no such column，
            # 导致整段 DDL 失败（页面 500）。
            stmts = _split_sql(ddl_full)
            for s in stmts:
                if s.lstrip().upper().startswith('CREATE TABLE'):
                    target.execute(s)
            target.commit()
            try:
                for tname, cols in _ddl_columns(ddl_full).items():
                    if tname == actual:
                        added = _ensure_table_columns(target, actual, cols)
                        if added:
                            print(f'[插件表升级] {plugin_id}.{actual} 自动补列: {", ".join(added)}')
            except Exception as _e:
                print(f'[插件表升级] {plugin_id}.{actual} 补列检查失败（不影响启动）: {_e}')
            for s in stmts:
                if not s.lstrip().upper().startswith('CREATE TABLE'):
                    target.execute(s)
            target.commit()
        except Exception:
            if row is None:  # 本次新插入的登记行（非重装沿用），建表失败即回滚
                main.execute('DELETE FROM plugin_tables WHERE plugin_id=? AND actual_name=?',
                             (plugin_id, actual))
                main.commit()
            raise
        inserted = True
    if ddl and register_only and row is None:
        inserted = True
    if not ddl and row is None:
        inserted = True
    return actual


def get_table_name(plugin_id, desired_name):
    """插件读写时获取实际表名（不写死表名，统一走本 API）：
    - 已登记：直接返回分配名
    - 未登记：按与 create_plugin_table 相同的规则补登记（沿用空闲表名或自动分配）
    返回实际表名 str。
    """
    main = _main_db()   # 登记表始终在主库
    row = main.execute('SELECT actual_name FROM plugin_tables WHERE plugin_id=? AND logical_name=?',
                       (plugin_id, desired_name)).fetchone()
    if row:
        return row['actual_name']
    hit = main.execute('SELECT plugin_id FROM plugin_tables WHERE actual_name=?',
                       (desired_name,)).fetchone()
    actual = _allocate_table_name(main, desired_name) if (hit and hit['plugin_id'] != plugin_id) else desired_name
    main.execute('INSERT INTO plugin_tables (plugin_id, logical_name, actual_name) VALUES (?,?,?)',
                 (plugin_id, desired_name, actual))
    main.commit()
    return actual


def suffix_table_name(plugin_id, base_name):
    """可选能力：动态建多张同构表时生成带时间戳后缀的表名（如 xxx_202610261730）。
    仅用于「一个插件按需动态生成多张结构相同的表」场景；常规单表请用 create_plugin_table()。
    表名会随调用时刻变化，不可用于重装后仍需恢复数据的持久业务表。
    """
    if not base_name.startswith(plugin_id + '_'):
        raise ValueError(f'表名必须以插件前缀「{plugin_id}_」开头')
    return f'{base_name}_{datetime.now().strftime("%Y%m%d%H%M")}'


def find_orphan_tables():
    """v12.6.6 孤儿表扫描：返回「没有任何启用中插件使用、也不在平台白名单」的表清单。
    每项：{name, rows, bytes, hint}
    判定规则：
    - 豁免：平台系统表/遗留表、旧 8 模块前缀、sqlite_* 内部表
    - 豁免：plugin_tables.actual_name（统一建表入口登记的）
    - 豁免：plugin_registry 中 enabled=1 的插件声明的 tables（JSON 数组）
    其余即为孤儿表。
    """
    import json
    db = get_db()
    # 1) plugin_tables 登记
    reg_actuals = {r['actual_name'] for r in db.execute(
        'SELECT actual_name FROM plugin_tables').fetchall()}
    # 2) 启用中插件声明的 tables（plugin_registry.tables 是 JSON 数组）
    for r in db.execute('SELECT id, tables FROM plugin_registry WHERE enabled=1').fetchall():
        try:
            for t in (json.loads(r['tables'] or '[]') or []):
                reg_actuals.add(t)
        except Exception:
            pass
    # 3) 所有用户表
    all_tabs = [x[0] for x in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name").fetchall()]
    out = []
    for t in all_tabs:
        if t in reg_actuals or t in _PLATFORM_SYSTEM_TABLES or t in _PLATFORM_LEGACY_TABLES:
            continue
        # 注意：不使用 _LEGACY_TABLE_PREFIXES 豁免——那个白名单是给「裸建表告警」用的，
        # 旧前缀插件卸载后，其前缀表正是要清理的孤儿（如 reqcollect_*）。
        # wbs_/univer_/ai_ 等在用表已通过 plugin_registry.tables 登记豁免。
        try:
            rows = db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        except Exception:
            rows = -1
        try:
            bytes_ = db.execute(
                "SELECT SUM(pgsize) FROM dbstat WHERE name=?", (t,)).fetchone()[0] or 0
        except Exception:
            bytes_ = 0
        prefix = t.split('_')[0] + '_' if '_' in t else '(无前缀)'
        out.append({'name': t, 'rows': rows, 'bytes': bytes_, 'hint': prefix})
    return out


def drop_orphan_table(table_name):
    """v12.6.6 删除指定孤儿表（带安全校验：必须在孤儿清单内才允许删）。
    返回 (ok, msg)。
    """
    db = get_db()
    orphans = {o['name'] for o in find_orphan_tables()}
    if table_name not in orphans:
        return False, f'表「{table_name}」不在孤儿清单内（可能是在用表或平台表），拒绝删除'
    try:
        db.execute(f'DROP TABLE IF EXISTS "{table_name}"')
        db.execute("DELETE FROM sqlite_sequence WHERE name=?", (table_name,))
        # 同步清掉 plugin_tables 里若有残留登记
        db.execute('DELETE FROM plugin_tables WHERE actual_name=?', (table_name,))
        db.commit()
        return True, f'已删除孤儿表「{table_name}」'
    except Exception as e:
        db.rollback()
        return False, f'删除失败：{e}'


def clean_orphan_registrations():
    """v12.7.10.9：清理孤儿登记——plugin_tables 里有登记，但对应物理表在目标库中不存在。
    只删“确定不存在”的登记行，已存在的表一律不动。返回被清理的条目描述列表。"""
    main = _main_db()
    removed = []
    try:
        rows = main.execute('SELECT plugin_id, logical_name, actual_name FROM plugin_tables').fetchall()
        for r in rows:
            db = _db_for_plugin_id(r['plugin_id'])
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                (r['actual_name'],)).fetchone()
            if not exists:
                main.execute('DELETE FROM plugin_tables WHERE plugin_id=? AND actual_name=?',
                             (r['plugin_id'], r['actual_name']))
                removed.append(f'{r["plugin_id"]}.{r["logical_name"]}→{r["actual_name"]}')
        if removed:
            main.commit()
    except Exception as e:
        removed.append(f'清理异常：{e}')
    return removed


def check_plugin_tables_integrity():
    """启动一致性校验（v12.4.5）：
    返回 (warnings, infos)：
    - warnings：登记的 actual_name 在 sqlite_master 中不存在（插件声明了表但未建/未走统一入口建错名）
    - infos：库中存在未登记的业务表（裸建表，建议改走 create_plugin_table() 补登记）
    存量平台表/存量插件表白名单豁免。
    """
    main = _main_db()
    warnings, infos = [], []
    try:
        rows = main.execute('SELECT plugin_id, logical_name, actual_name FROM plugin_tables '
                            'ORDER BY plugin_id, logical_name').fetchall()
        for r in rows:
            # v12.7.0：upload 插件的物理表在独立库，按插件路由目标库校验
            check_db = _db_for_plugin_id(r['plugin_id'])
            exists = check_db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                      (r['actual_name'],)).fetchone()
            if not exists:
                warnings.append(f'插件「{r["plugin_id"]}」登记表 {r["logical_name"]} → '
                                f'实际 {r["actual_name"]} 尚未建表，请检查是否调用 create_plugin_table()')
        # v12.9.0 双库同名表检测：同一插件的表在主库与自有库各有一份 → 只告警，平台不自动合并
        for r in rows:
            pid, actual = r['plugin_id'], r['actual_name']
            main_has = main.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                    (actual,)).fetchone() is not None
            own_has = False
            own_path = os.path.join(_app_dir(), 'data', pid + '.db')
            if os.path.exists(own_path):
                try:
                    oc = sqlite3.connect(own_path, timeout=3.0)
                    own_has = oc.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                         (actual,)).fetchone() is not None
                    oc.close()
                except Exception:
                    own_has = False
            if main_has and own_has:
                warnings.append(f'表「{actual}」在主库与插件「{pid}」自有库各有一份：AI 与备份会读到两份数据，'
                                f'请确认归属（平台不会自动合并，也不会搬动任何数据）')
        reg_actuals = {r['actual_name'] for r in rows}
        all_tabs = [x[0] for x in main.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()]
        legacy_retired = []
        for t in all_tabs:
            if t in reg_actuals or t in _PLATFORM_SYSTEM_TABLES or t in _PLATFORM_LEGACY_TABLES:
                continue
            if t.startswith(_LEGACY_TABLE_PREFIXES):
                continue
            # v12.10.3：插件已从代码库移除，它的遗留表不算"裸建表"，单独汇总提示
            owner = _RETIRED_TABLE_OWNERS.get(t)
            if owner:
                if owner not in legacy_retired:
                    legacy_retired.append(owner)
                continue
            infos.append(f'表「{t}」未走平台统一建表入口（建议插件改用 create_plugin_table() 登记）')
        if legacy_retired:
            infos.append('已移除插件（%s）的遗留表仍留在主库，未纳入任何插件；'
                         '如确认不再需要，可在「插件管理 → 数据库维护」中按孤儿表清理'
                         % '、'.join(legacy_retired))
    except Exception as e:
        warnings.append(f'表一致性校验执行异常：{e}')
    return warnings, infos
