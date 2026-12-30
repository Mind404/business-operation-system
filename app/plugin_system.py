# -*- coding: utf-8 -*-
"""
插件化基底：插件注册表 + 用户订阅 + 动态导航 + 路由守卫
v10.5.0 只保留 WBS：核心常驻（个人中心/工作台）+ 唯一业务插件 WBS（所有登录用户可用）
"""
import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from flask import g, session, current_app, redirect, url_for, request, flash, has_request_context, jsonify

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
_WHITELIST_PREFIX = ('/login', '/static', '/plugins', '/profile', '/logout')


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

# v12.7.10.15：平台自带的目录型插件（随安装包发布，不是外部插件）。
# 目录发现的插件默认按外部插件(dir)登记，命中这里的仍记为 builtin。
BUNDLED_DIR_PLUGINS = {'univer_sheet'}


def _manifest_install_type(pid, man):
    """v12.7.10.16：插件来源以 manifest 声明为准。
    source='builtin' → 平台内置；source='external' → 外部插件（目录接入）；
    未声明时按老规则兜底（bundled 标记 / 自带白名单 → 内置，其余 → 外部）。"""
    src = str((man or {}).get('source') or '').strip().lower()
    if src == 'builtin':
        return 'builtin'
    if src == 'external':
        return 'dir'
    if (man or {}).get('bundled') or pid in BUNDLED_DIR_PLUGINS:
        return 'builtin'
    return 'dir'

def _upload_plugin_ids():
    """外部接入插件 id 集合（install_type in upload/dir）。

    v13.0.0.7：这个集合只管**数据隔离**——外部接入插件的业务数据都放在独立库
    data/<id>.db 里，不能落主库。是否套"返回平台"外壳页由 _shell_plugin_ids() 决定，
    两者不能混用：目录型插件（如 version_plan）同样需要独立库，但它自带平台导航，
    不需要外壳页。"""
    global _upload_ids_cache
    if _upload_ids_cache is None:
        try:
            con = sqlite3.connect(current_app.config['DATABASE'], timeout=3.0)
            _upload_ids_cache = {r[0] for r in con.execute(
                "SELECT id FROM plugin_registry WHERE install_type IN ('upload','dir')").fetchall()}
            con.close()
        except Exception:
            _upload_ids_cache = set()
    return _upload_ids_cache


_shell_ids_cache = None


def _shell_plugin_ids():
    """需要平台外壳页（带"返回平台"顶栏）的插件：仅上传安装的 zip 包插件。

    目录型插件继承平台 base.html，本身已有平台导航，再套一层外壳就会变成双层导航。
    """
    global _shell_ids_cache
    if _shell_ids_cache is None:
        try:
            con = sqlite3.connect(current_app.config['DATABASE'], timeout=3.0)
            _shell_ids_cache = {r[0] for r in con.execute(
                "SELECT id FROM plugin_registry WHERE install_type='upload'").fetchall()}
            con.close()
        except Exception:
            _shell_ids_cache = set()
    return _shell_ids_cache

def _invalidate_upload_cache():
    global _upload_ids_cache, _shell_ids_cache
    _upload_ids_cache = None
    _shell_ids_cache = None

def _manifest_data_mode(plugin_id):
    """插件声明的数据模式：own_db（独立库）/ main_db_prefix（主库）/ ''（未声明）"""
    try:
        man = _manifest_map().get(plugin_id) or {}
        return str((man.get('data') or {}).get('mode') or '').strip()
    except Exception:
        return ''


def _plugin_db_path(plugin_id):
    """插件数据所在库路径；None = 平台主库。

    v17.8.26.0：判定改为「数据模式优先」，与插件是内置还是外部接入解耦。
    manifest 声明 data.mode=own_db 的插件（含内置化的需求工单、版本规划、部门测试）
    始终用自己的 data/<id>.db；main_db_prefix 或未声明的，再按 install_type 兜底：
    外部接入（upload/dir）→ 独立库，其余 → 主库。

    这样把目录插件登记成「平台内置」不会改变它的数据落点，历史数据和备份路径都不动。
    """
    if not plugin_id:
        return None
    mode = _manifest_data_mode(plugin_id)
    if mode == 'own_db':
        return os.path.join(_app_dir(), 'data', plugin_id + '.db')
    if mode == 'main_db_prefix':
        return None
    if plugin_id not in _upload_plugin_ids():
        return None
    return os.path.join(_app_dir(), 'data', plugin_id + '.db')


def own_db_plugin_ids(app=None):
    """所有使用独立库的插件 id（含内置化的自有库插件，供备份 / 自检 / 打包清单使用）"""
    ids = set()
    try:
        for pid in _manifest_map().keys():
            if _plugin_db_path(pid) is not None:
                ids.add(pid)
    except Exception:
        pass
    try:
        ids |= set(_upload_plugin_ids())
    except Exception:
        pass
    return ids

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
        # v17.8.3.2：新库默认 delete 日志，首次连接时切到 WAL 并持久化；已是 WAL 不重复加锁。
        try:
            if (conn.execute('PRAGMA journal_mode').fetchone() or [''])[0].lower() != 'wal':
                conn.execute('PRAGMA journal_mode=WAL')
        except Exception:
            pass
        conn.execute('PRAGMA busy_timeout = 5000')
        conn.execute('PRAGMA synchronous = NORMAL')
        setattr(g, key, conn)
    return conn

def get_db():
    """当前请求的数据库连接：上传插件的请求自动路由到其独立库，其余走主库"""
    return _db_for_plugin_id(_endpoint_plugin_id())


# v16.0.0.0 移植补丁：审批引擎的流程动作写回需要"按插件 id 取库"，
# 与当前请求所属插件无关。v13.0.0.35 原本没有这个函数，此处按 v15.1 同名实现补齐，
# 语义保持一致：上传/目录插件取 data/<id>.db，内置插件取平台主库。调用方负责 close()。
class _ReplayCursor(object):
    """回放缓存只读结果的轻量游标：支持 fetchone/fetchall/fetchmany/迭代。"""

    __slots__ = ('_rows', '_i', 'rowcount', 'lastrowid', 'description')

    def __init__(self, rows):
        self._rows = rows
        self._i = 0
        self.rowcount = len(rows)
        self.lastrowid = None
        self.description = None

    def fetchone(self):
        if self._i < len(self._rows):
            self._i += 1
            return self._rows[self._i - 1]
        return None

    def fetchall(self):
        out = self._rows[self._i:]
        self._i = len(self._rows)
        return list(out)

    def fetchmany(self, size=1):
        out = self._rows[self._i:self._i + size]
        self._i += len(out)
        return list(out)

    def __iter__(self):
        while self._i < len(self._rows):
            row = self._rows[self._i]
            self._i += 1
            yield row

    def close(self):
        return None


def _read_cache():
    try:
        from flask import g, has_app_context
        if not has_app_context():
            return None
        cache = getattr(g, '_plugin_read_cache', None)
        if cache is None:
            cache = {}
            setattr(g, '_plugin_read_cache', cache)
        return cache
    except Exception:
        return None


def _read_cache_clear():
    try:
        from flask import g, has_app_context
        if has_app_context():
            setattr(g, '_plugin_read_cache', {})
    except Exception:
        pass


class _RequestScopedConnection(object):
    """请求内共享的插件库连接代理。

    页面一个请求会跨多个插件取数（版本详情一次要查需求、WBS、测试、资料），
    旧代码每次 get_plugin_db() 都新建连接；20 人同时刷新时同一插件能开出
    几百个句柄，直接把 waitress 的 select 打爆。这里按插件复用一条连接，
    调用方手动 close() 变成空操作，统一由请求结束关闭。
    """

    __slots__ = ('_conn',)

    def __init__(self, conn):
        object.__setattr__(self, '_conn', conn)

    def close(self):
        return None

    # v17.11.6.0：同一请求内重复的「库结构探测」只做一次。
    # 页面各卡片反复 PRAGMA table_info / 查 sqlite_master 判断字段存在（转测单页一轮十几条），
    # 这类元数据在请求内不会变，缓存没有脏读风险；业务数据一律不缓存（写后立刻要读到新值）。
    def execute(self, sql, *args, **kwargs):
        conn = object.__getattribute__(self, '_conn')
        key = None
        try:
            if not kwargs and args:
                text = str(sql).lstrip().lower()
                if ('sqlite_master' in text) or text.startswith('pragma table_info') \
                        or text.startswith('pragma index_list') or text.startswith('pragma index_info'):
                    key = (id(conn), str(sql), repr(args[0]))
        except Exception:
            key = None
        if key is None:
            return conn.execute(sql, *args, **kwargs)
        cache = _read_cache()
        if cache is not None and key in cache:
            return _ReplayCursor(cache[key])
        cur = conn.execute(sql, *args, **kwargs)
        try:
            rows = cur.fetchall()
        except Exception:
            return cur
        if cache is not None:
            cache[key] = rows
        return _ReplayCursor(rows)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, '_conn'), name)

    def __setattr__(self, name, value):
        setattr(object.__getattribute__(self, '_conn'), name, value)


def _shared_plugin_conn(key, conn):
    """同一请求、同一插件只保留一条连接；无请求上下文时退回普通连接。"""
    try:
        from flask import g, has_app_context
        if not has_app_context():
            return conn
        cache = getattr(g, '_plugin_conn_cache', None)
        if cache is None:
            cache = {}
            setattr(g, '_plugin_conn_cache', cache)
        if key in cache:
            try:
                conn.close()
            except Exception:
                pass
            return cache[key]
        proxy = _RequestScopedConnection(conn)
        cache[key] = proxy
        return proxy
    except Exception:
        return conn


def _cached_plugin_conn(key):
    """命中请求级连接缓存就直接返回，不再新建连接。

    v17.9.50.0：_shared_plugin_conn 只在「新建完连接之后」才查缓存，
    于是循环里调 1050 次 get_plugin_db() 就真开了 1050 条连接再逐条丢掉
    （部门测试任务详情页实测开库 1074 次、2.3s）。这里提前查缓存。
    """
    try:
        from flask import g, has_app_context
        if not has_app_context():
            return None
        cache = getattr(g, '_plugin_conn_cache', None)
        if cache and key in cache:
            return cache[key]
    except Exception:
        pass
    return None


_WAL_OK = set()


def get_plugin_db(plugin_id):
    """当前请求的数据库连接：上传插件的请求自动路由到其独立库，其余走主库"""
    pdb = _plugin_db_path(plugin_id)
    _hit = _cached_plugin_conn(plugin_id or ('main' if pdb is None else pdb))
    if _hit is not None:
        return _hit
    if pdb is None:
        try:
            db_path = current_app.config['DATABASE']
        except Exception:
            db_path = None
        if not db_path:
            raise RuntimeError('无法确定平台主库路径（缺少应用上下文）')
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        conn.execute('PRAGMA busy_timeout = 30000')
        _track_plugin_conn(conn)
        return _shared_plugin_conn(plugin_id or 'main', conn)
    os.makedirs(os.path.dirname(pdb), exist_ok=True)
    conn = sqlite3.connect(pdb, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    # v17.11.6.0：WAL 是库文件持久属性，同一进程里每开一次库都回读一次纯属浪费
    # （慢盘一次 1~2ms，一页开 4~5 条连接就是白等十几毫秒）。进程内记住已确认过的路径。
    try:
        if pdb not in _WAL_OK and (conn.execute('PRAGMA journal_mode').fetchone() or [''])[0].lower() != 'wal':
            conn.execute('PRAGMA journal_mode=WAL')
        _WAL_OK.add(pdb)
    except Exception:
        pass
    conn.execute('PRAGMA busy_timeout = 30000')
    conn.execute('PRAGMA synchronous = NORMAL')
    _track_plugin_conn(conn)
    return _shared_plugin_conn(plugin_id or pdb, conn)


def _track_plugin_conn(conn):
    """请求内统一登记插件库连接，请求结束由 close_db 兜底关闭。

    各插件大量使用 get_plugin_db() 跨库取数，调用方不一定在 finally 里 close；
    60 人并发时这些连接会把文件句柄堆到上千，waitress 最终报
    “filedescriptor out of range in select()”。这里只登记、不改变返回类型，
    调用方已手动 close 的也能安全重复 close。
    """
    try:
        from flask import g, has_app_context
        if has_app_context():
            conns = getattr(g, '_plugin_db_conns', None)
            if conns is None:
                conns = []
                setattr(g, '_plugin_db_conns', conns)
            conns.append(conn)
    except Exception:
        pass
    return conn


def init_plugin_tables():
    """建表并注册插件（幂等）。每个插件自己管自己的表。"""
    from db_migrations import init_core_tables, init_wbs_tables, run_migrations
    db = get_db()
    # 核心表（用户、插件注册、订阅、版本记录）
    init_core_tables()
    # WBS 业务表
    init_wbs_tables()
    # 跑增量迁移
    run_migrations()
    # 注册插件清单（UPSERT：新库插入，旧库已有行刷新 desc/tables，保证表清单登记生效）
    # 注意：不更新 enabled/install_type，避免覆盖平台管理员的手动启停状态。
    # 目录 manifest 是插件身份的唯一真源：静态 PLUGINS 里的旧文案/旧入口不能盖掉 manifest。
    manifests = _manifest_map()
    for p in PLUGINS:
        man = manifests.get(p['id']) or {}
        name = man.get('name') or p['name']
        icon = man.get('icon') or p['icon']
        grp = man.get('group') or p['group']
        desc = man.get('description', p['desc'])
        endpoint = man.get('endpoint') or p['endpoint']
        tables = man.get('tables', p.get('tables', []))
        db.execute('''INSERT INTO plugin_registry
            (id, name, icon, grp, core, description, endpoint, tables) VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, icon=excluded.icon, grp=excluded.grp, core=excluded.core,
                description=excluded.description, endpoint=excluded.endpoint, tables=excluded.tables''',
            (p['id'], name, icon, grp, p['core'], desc, endpoint,
             json.dumps(tables, ensure_ascii=False)))
    # v12.1.0 目录自动发现：扫描 plugins/ 下带 manifest+blueprint 的插件，未登记则登记；
    # 已登记但仍是旧身份（如 dept_testing 从外链套壳改成部门测试）则按 manifest 刷新，
    # 只保留 enabled/install_type 两个平台管理字段。
    for pid, man in _manifest_map().items():
        if pid in [p['id'] for p in PLUGINS]:
            continue
        db.execute('''INSERT INTO plugin_registry
            (id, name, icon, grp, core, description, endpoint, tables, enabled, install_type)
            VALUES (?,?,?,?,?,?,?,?,1,?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, icon=excluded.icon, grp=excluded.grp,
                core=excluded.core, description=excluded.description,
                endpoint=excluded.endpoint, tables=excluded.tables''',
            (man.get('id', pid), man.get('name', pid), man.get('icon', '🧩'),
             man.get('group', '业务'), 1 if man.get('core') else 0,
             man.get('description', ''), man.get('endpoint', ''),
             json.dumps(man.get('tables', []), ensure_ascii=False),
             _manifest_install_type(pid, man)))
    # v17.8.26.0：内置化归一——manifest 声明 source=builtin 的目录插件（需求工单、版本规划），
    # 登记表统一记为 builtin：管理页显示「平台内置」，不可卸载（仍可停用）；
    # 数据落点由 data.mode=own_db 决定，不受 install_type 影响，历史库照旧。
    for _pid, _man in manifests.items():
        try:
            if str(_man.get('source') or '').strip().lower() != 'builtin':
                continue
            db.execute("UPDATE plugin_registry SET install_type='builtin' "
                       "WHERE id=? AND install_type<>'builtin'", (_pid,))
        except Exception:
            pass
    # v12.7.10.15：历史误登记纠正——目录里的外部插件曾被写成 builtin，页面显示成"平台内置"。
    # 只纠正"目录里确实存在、且业务表没落在主库"的行，避免库切换后读不到历史数据。
    try:
        import os as _os
        static_ids2 = {p['id'] for p in PLUGINS}
        _mmp = _manifest_map()
        _data_dir = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), 'data')
        for r in db.execute("SELECT id FROM plugin_registry WHERE install_type='builtin'").fetchall():
            pid = r['id']
            if pid in static_ids2 or pid in BUNDLED_DIR_PLUGINS or pid not in _mmp:
                continue
            if str((_mmp.get(pid) or {}).get('source') or '').strip().lower() == 'builtin':
                continue  # 声明为平台内置的，本轮就是要保留 builtin，不再改回 dir
            pdb = _os.path.join(_data_dir, pid + '.db')
            has_own = _os.path.isfile(pdb) and _os.path.getsize(pdb) > 0
            n_tab = db.execute('SELECT COUNT(*) c FROM plugin_tables WHERE plugin_id=?', (pid,)).fetchone()
            n_tab = n_tab['c'] if n_tab else 0
            if has_own or n_tab == 0:
                db.execute("UPDATE plugin_registry SET install_type='dir' WHERE id=?", (pid,))
                print(f'[插件类型纠正] {pid}: builtin -> dir（目录接入，按外部插件处理）')
    except Exception as e:
        print(f'[插件类型纠正] 跳过: {e}')

    # v17.8.3.2：注册表字段漂移修复——以代码 manifest 为唯一真源，刷新版本/来源/数据模式等
    # 元数据，只保留平台管理字段 enabled/install_type。旧库可能没有这些扩展列，按实际列存在性更新。
    try:
        _cols = {r[1] for r in db.execute('PRAGMA table_info(plugin_registry)').fetchall()}
        _meta_cols = {'version', 'compatible_platform', 'source', 'data_mode', 'manifest_json',
                      'permissions_json', 'gates_json', 'quota_json', 'owner_json', 'health_json', 'provider'}
        if _cols & _meta_cols:
            for pid, man in manifests.items():
                core = bool(man.get('core'))
                data = man.get('data') or {}
                data_mode = data.get('mode') or ('main_db_prefix' if (core or pid in ('wbs',)) else 'own_db')
                vals = {
                    'version': man.get('version') or '',
                    'compatible_platform': man.get('compatible_platform') or '',
                    'source': man.get('source') or ('builtin' if core else 'external'),
                    'data_mode': data_mode,
                    'manifest_json': json.dumps(man, ensure_ascii=False, sort_keys=True),
                    'permissions_json': json.dumps(man.get('permissions') or {'data_scopes': [], 'features': [], 'objects': {}}, ensure_ascii=False),
                    'gates_json': json.dumps((man.get('workflow') or {}).get('gates') or [], ensure_ascii=False),
                    'quota_json': json.dumps(man.get('quota') or {}, ensure_ascii=False),
                    'owner_json': json.dumps(man.get('owner') or {}, ensure_ascii=False),
                    'health_json': json.dumps(man.get('health') or {}, ensure_ascii=False),
                    'provider': man.get('provider') or '',
                }
                cols = [k for k in vals if k in _cols]
                if not cols:
                    continue
                db.execute('UPDATE plugin_registry SET %s WHERE id=?' % ', '.join('%s=?' % k for k in cols),
                           tuple(vals[k] for k in cols) + (pid,))
    except Exception as e:
        print(f'[插件注册表] 元数据同步跳过: {e}')

    # v10.5.0：清理已下线的注册与订阅记录（静态表+目录中都不存在的插件，如已卸载/删除的插件包）
    static_ids = [p['id'] for p in PLUGINS]
    manifest_ids = list(_manifest_map().keys())
    valid_ids = list(dict.fromkeys(static_ids + manifest_ids))
    placeholders = ','.join('?' * len(valid_ids))
    db.execute(f'DELETE FROM plugin_registry WHERE id NOT IN ({placeholders})', valid_ids)
    db.execute(f'DELETE FROM user_plugins WHERE plugin_id NOT IN ({placeholders})', valid_ids)
    db.commit()
    # v17.8.3.2：孤岛数据库隔离。已卸载插件的库/0 字节 stray 不再留在 data/ 根目录，
    # 否则备份页会把它们当“当前插件库”恢复。移动到 _orphan_backup_日期/，可逆、不删数据。
    try:
        import shutil
        from datetime import datetime as _dt
        _data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
        if os.path.isdir(_data_dir):
            _valid = set(valid_ids) | {'business'}
            _dest = os.path.join(_data_dir, '_orphan_backup_%s' % _dt.now().strftime('%Y%m%d'))
            for _f in sorted(os.listdir(_data_dir)):
                if not _f.endswith('.db'):
                    continue
                _src = os.path.join(_data_dir, _f)
                if not os.path.isfile(_src):
                    continue
                _pid = _f[:-3]
                try:
                    _size = os.path.getsize(_src)
                except OSError:
                    continue
                _stray_main = _pid in ('business', 'platform') and _size == 0
                if _pid in _valid and not _stray_main:
                    continue
                os.makedirs(_dest, exist_ok=True)
                _dst = os.path.join(_dest, _f)
                if os.path.exists(_dst):
                    _dst = os.path.join(_dest, '%s_%s' % (_dt.now().strftime('%H%M%S'), _f))
                shutil.move(_src, _dst)
                print(f'[孤岛库隔离] {_f} -> {os.path.relpath(_dst, _data_dir)}')
    except Exception as e:
        print(f'[孤岛库隔离] 跳过: {e}')
    _invalidate_upload_cache()  # v12.7.0：registry 可能已变化，失效 upload ids 缓存


def get_user_plugin_ids(user_id):
    """返回用户订阅的业务插件id集合；首次使用只给核心，不自动订阅任何业务插件。"""
    db = get_db()
    rows = db.execute('SELECT plugin_id FROM user_plugins WHERE user_id=?', (user_id,)).fetchall()
    return {r['plugin_id'] for r in rows}


def inject_nav_context():
    """注入模板导航：核心常驻 + 业务插件（仅启用可见）+ 系统管理入口由 base.html 按角色渲染"""
    user_id = session.get('user_id')
    if not user_id:
        return {'nav_core': [], 'nav_biz': [], 'nav_ext': [], 'nav_all_plugins': PLUGINS, 'user_subscribed': set()}
    registered = set(current_app.view_functions.keys())
    # v17.8.29.3 访客权限：访客只保留共享信息列表，不暴露工作台和任何内部插件
    if session.get('user_role') == 'guest':
        man = _manifest_map().get('univer_sheet') or {}
        one = {
            'id': 'univer_sheet', 'name': man.get('name', '共享信息列表'),
            'icon': man.get('icon', '📋'), 'group': man.get('group', '业务插件'),
            'core': 0, 'desc': man.get('description', ''), 'external': False,
            'endpoint': man.get('endpoint', 'univer_sheet.index'),
            'nav_path': man.get('url_prefix', '/univer'),
        }
        if one['endpoint'] not in registered:
            one = None
        return {'nav_core': [], 'nav_biz': [one] if one else [], 'nav_ext': [],
                'nav_all_plugins': [one] if one else [], 'user_subscribed': set()}
    enabled_ids = _enabled_ids()
    available = [p for p in PLUGINS if p['endpoint'] in registered and p['id'] in enabled_ids]
    core_plugins = [p for p in available if p['core'] and p['id'] != 'profile']  # v12.4.4 合并：个人中心并入工作台，导航只留工作台
    # 业务插件：静态表（wbs）+ 目录自动发现的新插件（启用的）
    biz_plugins = [p for p in available if not p['core']]
    for pid, man in _manifest_map().items():
        if pid not in enabled_ids or pid in [p['id'] for p in biz_plugins]:
            continue
        if man.get('core'):
            continue
        ep = man.get('endpoint', '')
        if ep not in registered:
            continue
        biz_plugins.append({
            'id': pid, 'name': man.get('name', pid), 'icon': man.get('icon', '🧩'),
            'group': man.get('group', '业务'), 'core': 0, 'desc': man.get('description', ''),
            'endpoint': ep, 'nav_path': man.get('url_prefix', man.get('nav_path', '/' + pid)),
            # v12.7.10.10：仅"上传安装"的插件算外来插件，导航走平台外壳页（带"返回平台"）；
            # 平台自带的目录型插件（univer_sheet 等，install_type=builtin）仍直接进页面，避免双层导航
            'external': (pid in _shell_plugin_ids()),
        })
    # v12.7.10.17：导航不再按来源分區，全部业务插件同一组显示（用户不需要感知插件来源）
    # nav_ext 保留键位只为兼容旧模板/旧上下文，恒为空
    nav_biz = biz_plugins
    nav_ext = []
    return {'nav_core': core_plugins, 'nav_biz': nav_biz, 'nav_ext': nav_ext,
            'nav_all_plugins': available, 'user_subscribed': set()}


def _plugin_enabled(pid):
    """读取插件启用状态（缺省视为启用）"""
    try:
        return _plugin_enabled_map().get(pid, True)
    except Exception:
        return True


# ============================================================
# v17.9.34.0：工作台聚合结果短缓存
# 20~30 人同时刷新工作台时，每个请求都要遍历所有已启用插件取待办（单次约 72 条 SQL），
# 30 并发下首屏 P95 接近 2 秒。这里按「账号 + 角色」缓存聚合结果：
#   - 有效期 12 秒，只影响统计与待办列表，不影响任何页面数据；
#   - 任何业务写入都会走 log_operation()，写入时清空缓存，自己刚做的动作立刻可见；
#   - 插件启停、登记表变化同样清空（见 plugin_registry 更新处）。
# ============================================================
_WB_CACHE = {}
_WB_CACHE_LOCK = threading.Lock()
_WB_CACHE_TTL = 12.0


def wb_cache_get(username, role):
    if not username:
        return None
    key = (username, role or '')
    with _WB_CACHE_LOCK:
        item = _WB_CACHE.get(key)
        if not item:
            return None
        if time.time() - item['ts'] > _WB_CACHE_TTL:
            _WB_CACHE.pop(key, None)
            return None
        return item['data']


def wb_cache_set(username, role, data):
    if not username:
        return
    with _WB_CACHE_LOCK:
        if len(_WB_CACHE) > 800:
            _WB_CACHE.clear()
        _WB_CACHE[(username, role or '')] = {'ts': time.time(), 'data': data}


def wb_cache_invalidate():
    with _WB_CACHE_LOCK:
        _WB_CACHE.clear()


def collect_my_todos(db, username):
    """v13.0.0.13 跨插件「我的待办」聚合。

    契约：插件在 plugins/<id>/routes.py 里提供 my_todos(db, username) -> list[dict]，
    平台按已启用插件逐个发现并调用。未启用、未实现、抛错、无数据一律跳过，
    单个插件出问题不影响其它插件的待办展示。
    """
    groups = []
    import importlib
    try:
        enabled = _enabled_ids()
    except Exception:
        enabled = set()
    # v16.0.3.0：PLUGINS 只是静态核心清单（profile/workbench/wbs），
    # 目录型插件（需求工单/版本规划/质量测试…）只在 plugin_registry 里，
    # 原来只遍历 PLUGINS 会让这些插件永远进不了工作台待办。这里合并登记表。
    candidates = [{'id': p.get('id'), 'name': p.get('name'), 'icon': p.get('icon')}
                  for p in PLUGINS if not p.get('core')]
    try:
        _con = sqlite3.connect(current_app.config['DATABASE'], timeout=3.0)
        _con.row_factory = sqlite3.Row
        _rows = _con.execute('SELECT id, name, icon FROM plugin_registry WHERE enabled=1').fetchall()
        _con.close()
        _static = {c['id'] for c in candidates}
        for r in _rows:
            if r['id'] in _static or r['id'] in ('profile', 'workbench'):
                continue
            candidates.append({'id': r['id'], 'name': r['name'], 'icon': r['icon']})
    except Exception:
        pass
    for p in candidates:
        pid = p.get('id')
        if not pid:
            continue
        if enabled and pid not in enabled:
            continue
        try:
            mod = importlib.import_module('plugins.%s.routes' % pid)
        except Exception:
            continue
        fn = getattr(mod, 'my_todos', None)
        if not callable(fn):
            continue
        try:
            items = fn(db, username) or []
        except Exception:
            continue
        if not items:
            continue
        groups.append({
            'plugin_id': pid,
            'plugin_name': p.get('name') or pid,
            'icon': p.get('icon') or '',
            'items': items,
        })
    # v16.0.0.0：审批引擎不是插件，但它的待办必须进工作台。
    # 口径与流程实例页一致：任务 pending，且指派给我（assignee_id）或我具备候选角色。
    # 引擎尚未建表（新库首次启动）或查询出错时静默跳过，不能拖垮其它插件的待办。
    try:
        _wf_items = _workflow_todos(db, username)
    except Exception:
        _wf_items = []
    if _wf_items:
        groups.append({
            'plugin_id': 'workflow',
            'plugin_name': '审批中心',
            'icon': '🧭',
            'items': _wf_items,
        })
    return groups


def collect_admin_approvals(db, username):
    """v17.9.13.0 全平台待审批总览（仅平台管理员）。

    与「我的待办」刻意分开：
    - 我的待办：只显示“这件事需要我做的下一步”，按人/角色过滤；
    - 全平台待审批：平台管理员看各插件/流程/平台表里所有待审批数量，只做统计和跳转。
    因此这里的数字不并入 todo_stats.total，也不触发邮件提醒。

    插件契约：plugins/<id>/routes.py 可提供 admin_approval_summary(db, username)
    -> list[dict]，每项含 key/name/count/url/icon/note。
    """
    if session.get('user_role') != 'platform_admin':
        return {'total': 0, 'cards': []}
    cards = []

    def add(key, name, count, url, icon='', note='', rank=99):
        cards.append({
            'key': key, 'name': name, 'count': max(0, int(count or 0)),
            'url': url, 'icon': icon, 'note': note, 'rank': rank,
        })

    # 平台主库里的审批：注册申请、锁定变更
    try:
        reg_n = db.execute("SELECT COUNT(*) c FROM user_registrations WHERE status='待审批'").fetchone()['c']
    except Exception:
        reg_n = 0
    add('platform_registration', '用户注册审批', reg_n,
        '/admin/users#pending-registrations', '👥', '新账号申请，通过后才建账号', 0)
    try:
        lock_n = db.execute("SELECT COUNT(*) c FROM lock_change_requests WHERE status='待审批'").fetchone()['c']
    except Exception:
        lock_n = 0
    add('platform_lock', '锁定变更审批', lock_n,
        url_for('index', lock_status='待审批', _anchor='lock-approval'), '🔒',
        '方案/测试方案/版本冻结后的解除申请', 1)

    # 流程引擎
    try:
        wf_n = db.execute("SELECT COUNT(*) c FROM wf_tasks WHERE status='pending'").fetchone()['c']
    except Exception:
        wf_n = 0
    add('workflow', '流程审批', wf_n, '/workflow/', '🧭', '所有待处理的流程任务', 2)

    # 各业务插件：逐个发现可选契约，单个插件异常不影响其它卡片
    import importlib
    try:
        enabled = _enabled_ids()
    except Exception:
        enabled = set()
    candidates = [{'id': p.get('id'), 'name': p.get('name'), 'icon': p.get('icon')}
                  for p in PLUGINS if not p.get('core')]
    try:
        _con = sqlite3.connect(current_app.config['DATABASE'], timeout=3.0)
        _con.row_factory = sqlite3.Row
        _rows = _con.execute('SELECT id, name, icon FROM plugin_registry WHERE enabled=1').fetchall()
        _con.close()
        _static = {c['id'] for c in candidates}
        for r in _rows:
            if r['id'] in _static or r['id'] in ('profile', 'workbench'):
                continue
            candidates.append({'id': r['id'], 'name': r['name'], 'icon': r['icon']})
    except Exception:
        pass
    rank_map = {'wbs': 3, 'demand_order': 4, 'version_plan': 5, 'dept_testing': 6}
    for p in candidates:
        pid = p.get('id')
        if not pid or (enabled and pid not in enabled):
            continue
        try:
            mod = importlib.import_module('plugins.%s.routes' % pid)
            fn = getattr(mod, 'admin_approval_summary', None)
            if not callable(fn):
                continue
            rows = fn(db, username) or []
        except Exception:
            continue
        for c in rows:
            if not isinstance(c, dict):
                continue
            add(c.get('key') or '%s_pending' % pid,
                c.get('name') or '%s 待审批' % (p.get('name') or pid),
                c.get('count') or 0, c.get('url') or '/',
                c.get('icon') or p.get('icon') or '📋', c.get('note') or '',
                rank_map.get(pid, 50))
    cards.sort(key=lambda c: (c['rank'], c['name']))
    return {'total': sum(c['count'] for c in cards), 'cards': cards}


def collect_global_search(q, username, per_plugin=5):
    """v17.8.3.2：跨插件全局搜索。

    契约：插件在 plugins/<id>/routes.py 提供 global_search(q, username) -> list[dict]，
    每项至少含 type/title/subtitle/url；插件自行做权限过滤，单个插件异常不影响其它插件。
    """
    q = (q or '').strip()
    if len(q) < 2:
        return []
    groups = []
    import importlib
    try:
        enabled = _enabled_ids()
    except Exception:
        enabled = set()
    candidates = [{'id': p.get('id'), 'name': p.get('name'), 'icon': p.get('icon')}
                  for p in PLUGINS if not p.get('core')]
    try:
        _con = sqlite3.connect(current_app.config['DATABASE'], timeout=3.0)
        _con.row_factory = sqlite3.Row
        _rows = _con.execute('SELECT id, name, icon FROM plugin_registry WHERE enabled=1').fetchall()
        _con.close()
        _static = {c['id'] for c in candidates}
        for r in _rows:
            if r['id'] in _static or r['id'] in ('profile', 'workbench'):
                continue
            candidates.append({'id': r['id'], 'name': r['name'], 'icon': r['icon']})
    except Exception:
        pass
    for p in candidates:
        pid = p.get('id')
        if not pid or (enabled and pid not in enabled):
            continue
        try:
            mod = importlib.import_module('plugins.%s.routes' % pid)
            fn = getattr(mod, 'global_search', None)
            if not callable(fn):
                continue
            items = fn(q, username) or []
        except Exception:
            continue
        for item in items[:per_plugin]:
            if not isinstance(item, dict) or not item.get('url'):
                continue
            item = dict(item)
            item.setdefault('plugin_id', pid)
            item.setdefault('plugin_name', p.get('name') or pid)
            item.setdefault('icon', p.get('icon') or '')
            groups.append(item)
    # 同一 URL 去重，按插件顺序稳定输出
    seen, out = set(), []
    for item in groups:
        key = item.get('url')
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _wf_todo_url(row):
    """审批待办的跳转地址：会签类业务单回到业务页，其余回审批详情。

    注意这里传的是「任务 + 实例」的联表行，id 是任务 id，所以显式挑出实例字段再算，
    不能把整行直接当成实例用（否则回退地址会拼成 /workflow/instance/<任务id>）。
    """
    try:
        from workflow_engine import business_entry_url
        return business_entry_url({
            'id': row['instance_id'] or '',
            'record_type': row['record_type'] or '',
            'context_json': row['context_json'] or '{}',
        })
    except Exception:
        return '/workflow/instance/%s' % ((row['instance_id'] if 'instance_id' in row.keys() else '') or '')


def _workflow_todos(db, username):
    """审批引擎待我处理的流程任务（v16.0.0.0 移植后接入工作台）。"""
    from datetime import date, datetime
    u = (username or '').strip()
    if not u:
        return []
    try:
        row = db.execute("SELECT id, role FROM users WHERE username=?", (u,)).fetchone()
    except Exception:
        return []
    if not row:
        return []
    uid, role = row['id'], row['role']
    try:
        rows = db.execute(
            "SELECT t.id, t.name, t.created_at, t.instance_id, i.title, i.def_key, i.current_node, "
            "i.record_type, i.record_id, i.context_json, i.initiator_name, i.created_at AS inst_at "
            "FROM wf_tasks t LEFT JOIN wf_instances i ON i.id = t.instance_id "
            "WHERE t.status = 'pending' "
            "  AND (t.assignee_id = ? OR (COALESCE(t.candidate_role,'') <> '' AND t.candidate_role = ?)) "
            "ORDER BY t.created_at ASC LIMIT 50", (uid, role)).fetchall()
    except Exception:
        return []
    today = date.today()
    items = []
    for r in rows:
        created = str(r['created_at'] or '')[:10]
        days = None
        if created:
            try:
                days = (datetime.strptime(created, '%Y-%m-%d').date() - today).days
            except Exception:
                days = None
        # 审批没有截止日期，用"已等着我几天"表达紧急度：挂起越久越靠前，
        # 复用工作台四格统计的 level 语义，避免模板另开一套口径。
        if days is None:
            level = 'none'
        elif days <= -7:
            level = 'overdue'
        elif days <= -3:
            level = 'soon'
        elif days <= -1:
            level = 'near'
        else:
            level = 'later'
        # v17.11.6.0：审批行要能直接看懂“这一条是什么单、卡在谁、等了多久”，
        # 原来只有任务名，审批人得点进去才知道审的是什么。
        subject = (r['title'] or r['def_key'] or '').strip()
        node = (r['current_node'] or '').strip()
        initiator = (r['initiator_name'] or '').strip()
        waited = None
        if r['inst_at']:
            try:
                waited = (today - datetime.strptime(str(r['inst_at'])[:10], '%Y-%m-%d').date()).days
            except Exception:
                waited = None
        detail_bits = []
        if subject:
            detail_bits.append('审批对象：%s' % subject)
        if node:
            detail_bits.append('当前节点：%s' % node)
        if initiator:
            detail_bits.append('发起人：%s' % initiator)
        if waited is not None:
            detail_bits.append('已等待 %d 天' % max(waited, 0))
        items.append({
            'id': r['id'],
            'title': r['name'] or '审批任务',
            'project': subject or '',
            'detail': ' · '.join(detail_bits[1:]) if len(detail_bits) > 1 else ' · '.join(detail_bits),
            'code': '审批',
            'wbs_code': '审批',
            'action': '审批',
            'status': '待我审批',
            'due': created,
            'days_left': days,
            'level': level,
            # v17.11.5.0：业务单挂的审批（转测会签）直接进业务页，审批人能看到整张单子；
            # 其余流程仍回审批详情。口径与审批后的回跳完全一致。
            'url': _wf_todo_url(r),
        })
    return items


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
_ROLE_LEVEL = {'platform_admin': 3, 'admin': 2, 'user': 1, 'guest': 1}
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
        # v17.8.29.3 访客权限：访客账号只允许共享信息列表。放在最前面，避免被 /、/admin、
        # /api/open/v1 等白名单或免守卫路由绕过。
        if session.get('user_role') == 'guest':
            _p = request.path or '/'
            if _p == '/' or _p == '':
                return redirect('/univer/')
            if _p in ('/favicon.ico',):
                return None
            if _p.startswith('/univer'):
                if not _plugin_enabled_map().get('univer_sheet', True):
                    return jsonify({'error': 'forbidden', 'message': '共享信息列表插件已停用'}), 403
                return None
            if _p.startswith(('/profile', '/logout', '/login', '/static')):
                return None
            if _p.startswith('/api/'):
                return jsonify({'error': 'forbidden', 'message': '访客账号仅可访问共享信息列表'}), 403
            flash('访客账号仅可访问共享信息列表', 'error')
            return redirect('/univer/')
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
        if not pid and ep and '.' in ep:
            # v12.7.10.22：插件卸载后注册记录已删、路径缓存也失效，但蓝图仍在进程里。
            # 用蓝图名回查，保证这类"孤儿蓝图"也能落到存在性判断，而不是继续执行抛 500。
            _bp = ep.split('.')[0]
            if _bp in _BIZ_ENDPOINTS:
                pid = _BIZ_ENDPOINTS[_bp]
        if not pid:
            return None
        # 核心常驻插件放行（不可停用）
        core_ids = {p['id'] for p in PLUGINS if p['core']}
        if pid in core_ids:
            return None
        # v12.7.10.22 修复：插件已卸载时注册记录已删除，旧的 blueprint 还在进程里，
        # 原来会继续执行并因数据表/目录缺失抛 500。这里先判存在性，给出友好提示。
        # v17.8.5.0：存在性与启停状态共用本请求已读取的插件状态表，避免重复查库。
        _status = _plugin_enabled_map()
        _exists = (not _status) or (pid in _status)  # 空表视为读取失败，不做误判
        if not _exists:
            flash(f'插件「{pid}」已卸载（业务数据表保留），重启系统后彻底移除', 'error')
            return redirect(url_for('index'))
        # v12.1.0 平台级停用拦截
        if not _status.get(pid, True):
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


def log_operation(module, action, detail, operator='系统', project_id=None, task_id=None,
                  db=None, strict=False):
    """统一操作日志入口（全系统共用）。

    v17.9.27：operation_logs 增加 project_id / task_id，WBS 项目页直接按项目过滤，
    不再另建一套项目留痕。
    - db 传入时复用调用方连接，可与业务写入同事务；
    - strict=True 时记录失败会抛错，供免审批等关键动作使用；
    - 默认仍静默，不影响普通业务。
    """
    sql = ('INSERT INTO operation_logs '
           '(module, action, detail, operator, project_id, task_id) VALUES (?,?,?,?,?,?)')
    params = (module, action, detail, operator, project_id, task_id)
    if db is not None:
        try:
            db.execute(sql, params)
            wb_cache_invalidate()
        except Exception as exc:
            if strict:
                raise
            print('[operation_logs] 写入失败：%s' % exc, flush=True)
        return
    con = None
    try:
        con = sqlite3.connect(current_app.config['DATABASE'], timeout=5.0)
        con.execute(sql, params)
        con.commit()
        wb_cache_invalidate()
    except Exception:
        if strict:
            raise
    finally:
        try:
            if con is not None:
                con.close()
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
    db = get_db()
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
    # 同上：登记表在主库，不受插件库路由影响
    try:
        con = sqlite3.connect(current_app.config['DATABASE'], timeout=3.0)
        con.row_factory = sqlite3.Row
        rows = con.execute('SELECT * FROM plugin_registry').fetchall()
        con.close()
    except Exception:
        return {}
    return {r['id']: r for r in rows}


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


# ============================================================
# v12.7.10.10 插件数据开放接口（OpenAPI v1）
# 约定：插件必须自带两个只读接口（路径固定，挂在插件自己的 url_prefix 下）：
#   GET <url_prefix>/__openapi/datasets        -> 声明可开放的数据集（表逻辑名/字段/行数/主键）
#   GET <url_prefix>/__openapi/rows?table=&limit=&offset= -> 分页返回该数据集的行
# 平台侧：进程内直接调用视图函数（不发 HTTP、不经过登录中间件），插件无需对外开放端口。
# ============================================================
OPENAPI_VERSION = 1
_OPENAPI_SUFFIX_DATASETS = '/__openapi/datasets'
_OPENAPI_SUFFIX_ROWS = '/__openapi/rows'
_OPENAPI_MAX_ROWS = 1000          # 单次调用行数硬上限（防止插件一次吐出整库）
_openapi_status_cache = {}


def invalidate_openapi_cache():
    """插件安装/卸载/启停后调用，重新探测开放接口。"""
    global _openapi_status_cache
    _openapi_status_cache = {}


def _plugin_url_prefix(pid):
    man = _manifest_map().get(pid) or {}
    up = man.get('url_prefix')
    if isinstance(up, (list, tuple)):
        up = up[0] if up else ''
    return str(up or '').rstrip('/')


def _openapi_endpoint(pid, suffix):
    """在当前 app 的 url_map 里找该插件开放接口的视图。返回 (view_func, rule) 或 (None, None)。"""
    try:
        app = current_app._get_current_object()
    except Exception:
        return None, None
    prefix = _plugin_url_prefix(pid)
    if not prefix:
        return None, None
    for rule in app.url_map.iter_rules():
        if rule.rule.endswith(suffix) and rule.rule.startswith(prefix):
            return app.view_functions.get(rule.endpoint), rule.rule
    return None, None


def _openapi_call(pid, suffix, query=None):
    """进程内直接调用插件开放接口视图（不发起 HTTP，不触发登录校验）。"""
    view, rule = _openapi_endpoint(pid, suffix)
    if not view:
        return None
    try:
        app = current_app._get_current_object()
        with app.test_request_context(rule, query_string=query or {}):
            rv = view()
        if isinstance(rv, tuple):
            rv = rv[0]
        if hasattr(rv, 'get_json'):
            return rv.get_json(silent=True)
        if isinstance(rv, (dict, list)):
            return rv
        if isinstance(rv, str):
            return json.loads(rv)
        return None
    except Exception as e:
        print('[插件开放接口] 调用失败 %s%s: %s' % (pid, suffix, e))
        return None


def plugin_openapi_status(pid):
    """探测插件开放接口是否可用，并取回数据集声明。结果按进程缓存。"""
    if pid in _openapi_status_cache:
        return _openapi_status_cache[pid]
    man0 = _manifest_map().get(pid) or {}
    if man0.get('openapi_exempt'):
        st = {'supported': False, 'exempt': True, 'tables': [],
              'reason': str(man0.get('openapi_exempt') or '参考镜像插件，不参与 AI 直读')}
        _openapi_status_cache[pid] = st
        return st
    has_rows = _openapi_endpoint(pid, _OPENAPI_SUFFIX_ROWS)[0] is not None
    ds = _openapi_call(pid, _OPENAPI_SUFFIX_DATASETS, {})
    if not has_rows:
        st = {'supported': False, 'reason': '未实现 %s（数据开放接口缺失）' % _OPENAPI_SUFFIX_ROWS, 'tables': []}
    elif not isinstance(ds, dict) or not isinstance(ds.get('tables'), list):
        st = {'supported': False, 'reason': '未实现 %s 或返回格式不符' % _OPENAPI_SUFFIX_DATASETS, 'tables': []}
    else:
        st = {'supported': True, 'version': ds.get('openapi'), 'tables': ds['tables'],
              'plugin': ds.get('plugin', pid)}
    _openapi_status_cache[pid] = st
    return st


def plugin_openapi_rows(pid, table, limit=200, offset=0):
    """按开放接口分页取数。返回 {'rows': [...], 'total': int|None, 'fields': [...]}，失败返回 None。"""
    try:
        limit = max(1, min(int(limit), _OPENAPI_MAX_ROWS))
        offset = max(0, int(offset))
    except Exception:
        limit, offset = 200, 0
    r = _openapi_call(pid, _OPENAPI_SUFFIX_ROWS,
                      {'table': table, 'limit': str(limit), 'offset': str(offset)})
    if not isinstance(r, dict):
        return None
    return {'rows': r.get('rows') or [], 'total': r.get('total'), 'fields': r.get('fields') or []}


def plugin_data_sources():
    """外部插件数据源清单（供平台 AI 读取）。

    数据开放是**开发时的硬要求**：插件必须实现 OpenAPI v1 两个只读接口（见《插件开发规范》§13）。
    平台优先走开放接口（access='openapi'）；老插件/未实现接口的，回退直读 data/<插件id>.db
    （access='db'，AI 上下文会显式标注"直读兜底"，不假装接口已开放）。

    manifest 的 `data_open` 仍用于边界声明（可选）：
        'data_open': {'ai_readable': True, 'tables': [...], 'description': '...'}
    """
    out = []
    try:
        enabled = _enabled_ids()
    except Exception:
        enabled = set()
    builtin = {p['id'] for p in PLUGINS}
    data_dir = os.path.join(_app_dir(), 'data')
    for pid, man in _manifest_map().items():
        if pid in builtin:
            continue
        decl = man.get('data_open') or {}
        tables = list(decl.get('tables') or man.get('tables') or [])
        st = plugin_openapi_status(pid)
        if st.get('supported'):
            api_tables = [t.get('name') for t in st.get('tables') or [] if isinstance(t, dict) and t.get('name')]
            if api_tables:
                tables = api_tables
        out.append({
            'id': pid,
            'name': man.get('name', pid),
            'enabled': pid in enabled,
            'install_type': _manifest_install_type(pid, man),
            'ai_readable': bool(decl.get('ai_readable', True)),
            'tables': tables,
            'db_path': os.path.join(data_dir, pid + '.db'),
            'note': decl.get('description', ''),
            'access': 'openapi' if st.get('supported') else 'db',
            'openapi': st,
        })
    return out


def plugin_manifest(pid):
    """取插件 manifest：内置静态表优先，其次目录发现的外部插件。"""
    for p in PLUGINS:
        if p['id'] == pid:
            return dict(p)
    return dict(_manifest_map().get(pid) or {})


def plugin_home_url(pid):
    """插件首页 URL（用于平台外壳页 iframe 嵌入）。"""
    man = plugin_manifest(pid)
    ep = man.get('endpoint')
    if ep:
        try:
            return url_for(ep)
        except Exception:
            pass
    return man.get('url_prefix') or ('/' + pid)


def plugin_is_external(pid):
    """是否外来插件（需要外壳页）：仅限上传安装（install_type=upload），平台自带/目录型不算。"""
    if any(p['id'] == pid for p in PLUGINS):
        return False
    return pid in _shell_plugin_ids()


def _plugin_enabled_map():
    """当前请求内读取一次插件启停状态。

    路由守卫、导航上下文、待办聚合都会判断插件是否启用；原来每个调用点各开一次
    主库连接。请求级缓存把同一次页面请求里的重复查询收敛为一次，停用/启用操作
    仍会在下一次请求立即生效。
    """
    cache = getattr(g, '_plugin_enabled_map_cache', None) if has_request_context() else None
    if cache is not None:
        return cache
    status = {}
    try:
        # v17.9.49.0：复用请求级主库连接，不再每个请求单独开一次库
        con = _main_db()
        rows = con.execute('SELECT id, enabled FROM plugin_registry').fetchall()
        status = {r['id']: bool(r['enabled']) for r in rows}
    except Exception:
        status = {}
    if has_request_context():
        g._plugin_enabled_map_cache = status
    return status


def _enabled_ids():
    # v12.7.10.14：上传插件请求内 get_db() 会被路由到插件独立库，
    # 系统表 plugin_registry 必须走主库独立短连接，否则 no such table。
    return {pid for pid, enabled in _plugin_enabled_map().items() if enabled}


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
        # v12.7.10.16：是否在 manifest 里显式声明了来源（未声明的外部插件会在管理页提示补声明）
        try:
            _man = _manifest_map().get(pid) or {}
            item['source_declared'] = bool(str(_man.get('source') or '').strip())
            item['source'] = str(_man.get('source') or '').strip()
            item['data_mode'] = str((_man.get('data') or {}).get('mode') or '').strip()
        except Exception:
            item['source_declared'] = False
            item['source'] = ''
            item['data_mode'] = ''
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
    if row['install_type'] not in ('upload', 'dir'):
        return False, '平台内置功能不可卸载；仅"上传安装 / 目录接入"的外部插件可卸载'
    db = get_db()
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
    invalidate_openapi_cache()  # v12.7.10.10：新装的插件要重新探测数据开放接口
    return True, f'插件 {plugin_id} 已卸载（业务数据表保留）。重启系统后彻底移除。'


def register_uploaded_plugin(plugin_id, manifest, blueprint=None):
    """上传安装后登记：写入 registry（install_type=upload）+ 即时注册蓝图 + 更新守卫缓存"""
    db = get_db()
    db.execute('''INSERT INTO plugin_registry
        (id, name, icon, grp, core, description, endpoint, tables, enabled, install_type)
        VALUES (?,?,?,?,?,?,?,?,1,'upload')
        ON CONFLICT(id) DO UPDATE SET
            name=excluded.name, icon=excluded.icon, grp=excluded.grp, core=excluded.core,
            description=excluded.description, endpoint=excluded.endpoint, tables=excluded.tables,
            enabled=1, install_type='upload' ''',
        (plugin_id, manifest.get('name', plugin_id), manifest.get('icon', '🧩'),
         manifest.get('group', '业务'), 1 if manifest.get('core') else 0,
         manifest.get('description', ''), manifest.get('endpoint', ''),
         json.dumps(manifest.get('tables', []), ensure_ascii=False)))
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
    invalidate_openapi_cache()  # v12.7.10.10：新装插件的开放接口需重新探测
    return True


# ============================================================
# v12.4.5 插件表管理：统一建表入口 + 表名分配 + 一致性校验
# 目标：名字相近的插件分散开发也不会撞表；插件表名不写死，统一走平台 API 取实际名
# ============================================================

# 存量（v12.4.5 之前已存在）平台业务表前缀——白名单豁免，不提示未登记
_LEGACY_TABLE_PREFIXES = ('wf_', 'wbs_', 'reqcollect_', 'test_', 'ai_', 'production_', 'bug_',
                          'delivery_', 'device_', 'gantt_', 'material_', 'ota_', 'tech_',
                          'version_', 'approval_', 'bom_', 'contract_', 'defect_', 'dev_',
                          'milestone_', 'quality_', 'requirement_', 'requisition_', 'revenue_',
                          'software_', 'timeline_', 'warehouse_')
# 平台系统表（非插件业务表）
_PLATFORM_SYSTEM_TABLES = {'schema_version', 'plugin_registry', 'plugin_tables',
                           'user_plugins', 'operation_logs', 'ai_providers',
                           'ai_chat_logs', 'approval_requests',
                           # v12.7.10.10 平台自身新表（非插件建表，无需登记 plugin_tables）
                           'user_sessions', 'user_sessions_dev', 'ui_prefs',
                           # v17.8.29.3 平台账号注册与锁定变更审批表由 db_migrations 统一建表，
                           # 不是插件业务表；登记进系统表白名单，避免插件管理页误报“未统一建表”。
                           'user_registrations', 'lock_change_requests',
                           # v17.9.13.0 邮件提醒表：平台基础设施，不是插件业务表
                           'email_settings', 'email_outbox', 'email_sent_todos'}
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
        try:
            target.executescript(ddl.replace(desired_name, actual))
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
        reg_actuals = {r['actual_name'] for r in rows}
        all_tabs = [x[0] for x in main.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()]
        for t in all_tabs:
            if t in reg_actuals or t in _PLATFORM_SYSTEM_TABLES or t in _PLATFORM_LEGACY_TABLES:
                continue
            if t.startswith(_LEGACY_TABLE_PREFIXES):
                continue
            infos.append(f'表「{t}」未走平台统一建表入口（建议插件改用 create_plugin_table() 登记）')
    except Exception as e:
        warnings.append(f'表一致性校验执行异常：{e}')
    return warnings, infos

# ============================================================
# v13.0.0.1 启动自愈：外部插件表结构与独立库缺失自动修复
# 背景：插件建表原是"页面首次访问时惰性触发"，一旦插件库缺失/被清空，
#       管理页会满是"尚未建表"告警，且用户不点开插件页就永远不自愈。
# ============================================================
def _seed_dir():
    return os.path.join(_app_dir(), 'data', '_seed')


def restore_plugin_db_if_empty(plugin_id):
    """插件独立库缺失/空库时，从 data/_seed/<id>.db 恢复一份。
    只恢复"空库"，绝不覆盖已有数据。返回 (是否恢复, 说明)"""
    src = os.path.join(_seed_dir(), plugin_id + '.db')
    dst = os.path.join(_app_dir(), 'data', plugin_id + '.db')
    if not os.path.isfile(src):
        return False, '无种子库'
    need = False
    try:
        if not os.path.isfile(dst) or os.path.getsize(dst) < 4096:
            need = True
        else:
            con = sqlite3.connect(dst, timeout=3.0)
            n = len(con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall())
            con.close()
            need = (n == 0)
    except Exception:
        need = True
    if not need:
        return False, '库正常'
    try:
        import shutil
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        for suffix in ('-wal', '-shm'):
            side = dst + suffix
            if os.path.isfile(side):
                os.remove(side)
        return True, '已从种子库恢复'
    except Exception as e:
        return False, f'恢复失败：{e}'


def ensure_external_plugin_tables():
    """启动时把所有外部插件（upload / dir）的表真实建出来（幂等）。
    返回可读报告列表。"""
    report = []
    try:
        import importlib
        from plugins import discover_plugins
    except Exception as e:
        return [f'无法加载插件包：{e}']
    _found = discover_plugins()
    _pairs = _found.items() if hasattr(_found, 'items') else _found
    for pid, mod in _pairs:
        try:
            man = getattr(mod, 'manifest', {}) or {}
            # v17.8.26.0：按「有没有独立库」判断，而不是按 install_type。
            # 内置化之后需求工单/版本规划仍是 own_db，仍需要在启动时建表、缺失时从种子库恢复。
            if _plugin_db_path(pid) is None:
                continue  # 主库插件（wbs/共享信息列表等）的表在 init_plugin_tables 里已建
            restored, note = restore_plugin_db_if_empty(pid)
            target = None
            try:
                target = importlib.import_module(f'plugins.{pid}.routes')
            except ModuleNotFoundError as e:
                # 少数内置插件（如 file_center）把路由直接写在包 __init__ 里，
                # 没有单独的 routes.py；回退到包模块，避免启动自愈时报“路由导入失败”。
                if e.name == f'plugins.{pid}.routes':
                    target = importlib.import_module(f'plugins.{pid}')
                else:
                    report.append(f'{pid}: 路由导入失败 {e}')
                    continue
            except Exception as e:
                report.append(f'{pid}: 路由导入失败 {e}')
                continue
            fn = getattr(target, 'ensure_schema', None)
            pdb = os.path.join(_app_dir(), 'data', pid + '.db')
            before = 0
            if os.path.isfile(pdb):
                try:
                    con = sqlite3.connect(pdb, timeout=3.0)
                    before = len(con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'").fetchall())
                    con.close()
                except Exception:
                    before = 0
            if not callable(fn):
                # 内置/自带建表的插件没有 ensure_schema 是正常情况；
                # 只有刚从种子库恢复却仍无建表入口时才值得提示。
                if restored:
                    report.append(f'{pid}: 已恢复种子库，但缺 ensure_schema，请打开插件页触发建表')
                continue
            fn()
            n = before
            if os.path.isfile(pdb):
                try:
                    con = sqlite3.connect(pdb, timeout=3.0)
                    n = len(con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'").fetchall())
                    con.close()
                except Exception:
                    pass
            # 只在真正发生恢复/补表时上报，正常启动不再逐插件刷“表就绪”。
            if restored or before == 0:
                report.append(f'{pid}: 表就绪（{n} 张）' + (f'，{note}' if restored else ''))
        except Exception as e:
            report.append(f'{pid}: 自愈失败 {e}')
    return report

