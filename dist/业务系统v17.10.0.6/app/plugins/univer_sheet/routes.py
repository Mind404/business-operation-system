# -*- coding: utf-8 -*-
"""共享信息列表插件。

本插件将 Univer 开源项目（https://github.com/dream-num/univer，v1.3.1）
官方 SDK 构建产物真实接入平台：

- 前端：Univer 官方表格引擎（公式/样式/合并/筛选/多工作表/编辑框），
  界面为 Univer 官方 UI（中文语言包），非仿制。
- 协议：房间（共享表格）+ 快照 JSON 存取 + 乐观锁版本递增；协同采用
  5 秒轮询同步，加载服务端快照重建本地实例。
- 存储：插件自管表 univer_rooms，state 为 Univer Workbook 快照 JSON
  全文，可随平台数据库一起备份/恢复。

权限约定（v17.8.29.3 访客权限）：
- 访客（role=guest）只能通过共享信息列表访问被授权的表格，不能新建。
- 表格级 ACL：创建者/管理员始终可读写；被授权人员按 can_read/can_write 访问。
- 历史表格默认 acl_mode=all_internal，保持内部全员可读写；新建表格默认 restricted。
- 删除/重命名/授权：创建者/管理员；彻底删除：管理员。
"""
from plugins import listkit
import io
import json
import os
import re
import sqlite3
import urllib.parse

from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, jsonify, session, abort, Response, send_file)
from flask import g

from plugins.base import make_blueprint
from plugin_system import log_operation, create_plugin_table

bp = make_blueprint('univer_sheet', __name__, static_url_path='/univer/static')


MANAGER_ROLES = ('admin', 'platform_admin')
ROOM_NAME_RE = re.compile(r'^[\w\u4e00-\u9fff\u3000-\u303f\-]{1,50}$')
MAX_STATE_BYTES = 12 * 1024 * 1024   # 单表格快照上限 12MB


def get_db():
    if 'db' not in g:
        from flask import current_app
        g.db = sqlite3.connect(current_app.config['DATABASE'])
        g.db.row_factory = sqlite3.Row
    return g.db


@bp.teardown_request
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()


def _init_tables():
    """插件自管表：走平台统一建表入口（登记 plugin_tables + 幂等建表 + 老库补列），
    消除插件管理页「未走统一建表入口」提示（v12.5.39）"""
    create_plugin_table('univer_sheet', 'univer_rooms', '''
    CREATE TABLE IF NOT EXISTS univer_rooms (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        name        TEXT NOT NULL UNIQUE,
        description TEXT DEFAULT '',
        created_by  TEXT NOT NULL,
        created_at  TEXT DEFAULT (datetime('now','localtime')),
        updated_at  TEXT,
        updated_by  TEXT,
        version     INTEGER DEFAULT 0,
        state       TEXT DEFAULT '',
        deleted     INTEGER DEFAULT 0,
        deleted_at  TEXT,
        deleted_by  TEXT,
        acl_mode    TEXT DEFAULT 'all_internal'
    );
    CREATE INDEX IF NOT EXISTS idx_univer_rooms_created ON univer_rooms(created_by);
    ''')
    create_plugin_table('univer_sheet', 'univer_room_acl', '''
    CREATE TABLE IF NOT EXISTS univer_room_acl (
        room_id     INTEGER NOT NULL,
        username    TEXT NOT NULL,
        can_read    INTEGER DEFAULT 1,
        can_write   INTEGER DEFAULT 0,
        granted_by  TEXT DEFAULT '',
        granted_at  TEXT DEFAULT '',
        PRIMARY KEY (room_id, username)
    );
    CREATE INDEX IF NOT EXISTS idx_univer_room_acl_user ON univer_room_acl(username);
    ''')
    db = get_db()
    cols = [r[1] for r in db.execute('PRAGMA table_info(univer_rooms)').fetchall()]
    for col, ddl in (
        ('description', "ALTER TABLE univer_rooms ADD COLUMN description TEXT DEFAULT ''"),
        ('updated_at', "ALTER TABLE univer_rooms ADD COLUMN updated_at TEXT"),
        ('updated_by', "ALTER TABLE univer_rooms ADD COLUMN updated_by TEXT"),
        ('version', "ALTER TABLE univer_rooms ADD COLUMN version INTEGER DEFAULT 0"),
        ('state', "ALTER TABLE univer_rooms ADD COLUMN state TEXT DEFAULT ''"),
        ('deleted', "ALTER TABLE univer_rooms ADD COLUMN deleted INTEGER DEFAULT 0"),
        ('deleted_at', "ALTER TABLE univer_rooms ADD COLUMN deleted_at TEXT"),
        ('deleted_by', "ALTER TABLE univer_rooms ADD COLUMN deleted_by TEXT"),
        ('acl_mode', "ALTER TABLE univer_rooms ADD COLUMN acl_mode TEXT DEFAULT 'all_internal'"),
    ):
        if col not in cols:
            db.execute(ddl)
    db.commit()


def _username():
    return session.get('username', '')


def _role(role=None):
    return role or session.get('user_role') or session.get('role') or ''


def _is_manager(role=None):
    return _role(role) in MANAGER_ROLES


def _is_guest(role=None):
    return _role(role) == 'guest'


def _active_users():
    """可被授权的人员列表（主库 users）。"""
    try:
        return get_db().execute(
            "SELECT username, display_name, role FROM users "
            "WHERE is_active=1 AND COALESCE(deleted,0)=0 ORDER BY username").fetchall()
    except Exception:
        return []


def _acl_map(username=None):
    """当前用户在各表格的授权：{room_id: (can_read, can_write)}。"""
    u = username or _username()
    if not u:
        return {}
    key = '_uv_acl_' + u
    cached = getattr(g, key, None)
    if cached is not None:
        return cached
    out = {}
    try:
        for r in get_db().execute(
                'SELECT room_id, can_read, can_write FROM univer_room_acl WHERE username=?', (u,)):
            out[int(r['room_id'])] = (int(r['can_read'] or 0), int(r['can_write'] or 0))
    except Exception:
        out = {}
    setattr(g, key, out)
    return out


def _can_read(room, username=None, role=None):
    if not room:
        return False
    u = username or _username()
    r = _role(role)
    if _is_manager(r) or (room['created_by'] or '') == u:
        return True
    acl = _acl_map(u).get(int(room['id']))
    if acl and (acl[0] or acl[1]):
        return True
    mode = (room['acl_mode'] if 'acl_mode' in room.keys() else 'all_internal') or 'all_internal'
    return mode == 'all_internal' and not _is_guest(r)


def _can_write(room, username=None, role=None):
    if not room:
        return False
    u = username or _username()
    r = _role(role)
    if _is_manager(r) or (room['created_by'] or '') == u:
        return True
    acl = _acl_map(u).get(int(room['id']))
    if acl and acl[1]:
        return True
    mode = (room['acl_mode'] if 'acl_mode' in room.keys() else 'all_internal') or 'all_internal'
    return mode == 'all_internal' and not _is_guest(r)


def _can_manage(room, username=None, role=None):
    if not room:
        return False
    return _is_manager(_role(role)) or (room['created_by'] or '') == (username or _username())


def _get_room(rid, need_state=False, include_deleted=False):
    db = get_db()
    _init_tables()
    cols = ('id,name,description,created_by,created_at,updated_at,updated_by,version,'
            'deleted,deleted_at,deleted_by,acl_mode')
    if need_state:
        cols += ',state'
    cond = '' if include_deleted else ' AND deleted=0'
    return db.execute(
        'SELECT %s FROM univer_rooms WHERE id=?%s' % (cols, cond), (rid,)).fetchone()


def _selected_usernames(field):
    valid = {u['username'] for u in _active_users()}
    return {x.strip() for x in request.form.getlist(field) if x and x.strip() in valid}


def _save_acl(rid, read_set, write_set, actor, mode='restricted'):
    """整体替换某张表的 ACL；写权限自动补读权限。"""
    db = get_db()
    _init_tables()
    read_set = set(read_set or ()) | set(write_set or ())
    db.execute('DELETE FROM univer_room_acl WHERE room_id=?', (rid,))
    now = None
    try:
        from datetime import datetime
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        now = ''
    for u in sorted(read_set):
        db.execute(
            'INSERT OR REPLACE INTO univer_room_acl(room_id,username,can_read,can_write,granted_by,granted_at) '
            'VALUES (?,?,?,?,?,?)',
            (rid, u, 1, 1 if u in write_set else 0, actor or '', now))
    db.execute('UPDATE univer_rooms SET acl_mode=? WHERE id=?', (
        mode if mode in ('restricted', 'all_internal') else 'restricted', rid))
    db.commit()
    # 当前请求内刷新缓存即可；下一次请求会重新读库
    try:
        delattr(g, '_uv_acl_' + (actor or ''))
    except Exception:
        pass


# ---------------------------------------------------------------- 页面 ----

@bp.route('/univer/')
def index():
    """房间（共享表格）列表：按 ACL 只列出当前用户可读的表格。"""
    _init_tables()
    db = get_db()
    kw = (request.args.get('q') or '').strip()
    where = 'deleted=0'
    args = []
    _qc, _qa = listkit.like_any(kw, ['name', 'description', 'created_by'])
    if _qc:
        where += ' AND ' + _qc
        args.extend(_qa)
    rows = db.execute(
        'SELECT id,name,description,created_by,created_at,updated_at,updated_by,version,acl_mode '
        'FROM univer_rooms WHERE %s '
        'ORDER BY COALESCE(updated_at, created_at) DESC, id DESC' % where, tuple(args)
    ).fetchall()
    # 可见性由 ACL 逐行判定（不能进 SQL），所以先按关键词在库里筛，再在内存里过权限，
    # 最后只对当前这一页渲染卡片；总数按「你能看到的」算。
    visible = []
    for r in rows:
        if not _can_read(r):
            continue
        d = dict(r)
        d['can_write'] = _can_write(r)
        visible.append(d)
    total = len(visible)
    page, per = listkit.parse_page(request.args, size=24, max_size=96)
    pages = max(1, (total + per - 1) // per)
    page = min(page, pages)
    rooms = visible[(page - 1) * per: page * per]
    if _is_manager():
        recycle_count = db.execute(
            'SELECT COUNT(*) FROM univer_rooms WHERE deleted=1').fetchone()[0]
    elif _is_guest():
        recycle_count = 0
    else:
        recycle_count = db.execute(
            'SELECT COUNT(*) FROM univer_rooms WHERE deleted=1 AND created_by=?',
            (_username(),)).fetchone()[0]
    return render_template('univer_index.html', rooms=rooms, q=kw, total=total,
                           page=page, pages=pages, size=per,
                           qs=listkit.pager_qs(request.query_string),
                           is_manager=_is_manager(),
                           is_guest=_is_guest(),
                           username=_username(),
                           users=[] if _is_guest() else _active_users(),
                           recycle_count=recycle_count)


@bp.route('/univer/new', methods=['POST'])
def new_room():
    """新建共享表格：默认 restricted，创建者/管理员/被勾选人员可见。"""
    if _is_guest():
        abort(403, description='访客不能新建共享表格')
    name = (request.form.get('name') or '').strip()
    desc = (request.form.get('description') or '').strip()
    mode = (request.form.get('acl_mode') or 'restricted').strip()
    if mode not in ('restricted', 'all_internal'):
        mode = 'restricted'
    db = get_db()
    _init_tables()
    if not name:
        flash('请输入表格名称', 'error')
    elif not ROOM_NAME_RE.match(name):
        flash('名称限 1-50 个汉字/字母/数字/下划线/短横线，且不含空格或特殊符号', 'error')
    elif db.execute('SELECT id FROM univer_rooms WHERE name=?', (name,)).fetchone():
        flash(f'已存在同名共享表格「{name}」，请换一个名称', 'error')
    else:
        try:
            creator = _username()
            new_id = db.execute(
                'INSERT INTO univer_rooms (name, description, created_by, acl_mode) VALUES (?,?,?,?)',
                (name, desc, creator, mode)).lastrowid
            # 创建者自动拥有读写权限；被勾选的可编辑人员自动补可读。
            writes = _selected_usernames('write_users')
            reads = _selected_usernames('read_users') | writes
            reads.add(creator)
            writes.add(creator)
            _save_acl(new_id, reads, writes, creator, mode)
            log_operation('共享信息列表', '新建共享表格', f'新建「{name}」(id={new_id})', creator)
            flash(f'共享表格「{name}」已创建', 'ok')
            return redirect(url_for('univer_sheet.open_room', rid=new_id))
        except Exception as e:
            db.rollback()
            flash(f'创建失败：{e}', 'error')
    return redirect(url_for('univer_sheet.index'))


@bp.route('/univer/<int:rid>/')
def open_room(rid):
    """打开共享表格（Univer 官方 UI 渲染）"""
    room = _get_room(rid, need_state=True)
    if not room or not _can_read(room):
        abort(404, description='共享表格不存在或无权访问')
    return render_template('univer_room.html', room=room, username=_username(),
                           is_manager=_is_manager(),
                           can_write=_can_write(room),
                           can_manage=_can_manage(room))


@bp.route('/univer/<int:rid>/acl', methods=['GET', 'POST'])
def manage_acl(rid):
    """表格级权限：创建者/管理员可切换 restricted/all_internal 并勾选人员。"""
    room = _get_room(rid)
    if not room:
        abort(404, description='共享表格不存在')
    if not _can_manage(room):
        abort(403, description='仅创建者或管理员可管理权限')
    db = get_db()
    _init_tables()
    if request.method == 'POST':
        mode = (request.form.get('acl_mode') or 'restricted').strip()
        if mode not in ('restricted', 'all_internal'):
            mode = 'restricted'
        writes = _selected_usernames('write_users')
        reads = _selected_usernames('read_users') | writes
        reads.add(room['created_by'] or _username())
        writes.add(room['created_by'] or _username())
        _save_acl(rid, reads, writes, _username(), mode)
        log_operation('共享信息列表', '调整表格权限', f'「{room["name"]}」mode={mode}', _username())
        flash('权限已保存', 'ok')
        return redirect(url_for('univer_sheet.manage_acl', rid=rid))
    acl = {}
    for a in db.execute('SELECT username, can_read, can_write FROM univer_room_acl WHERE room_id=?', (rid,)):
        acl[a['username']] = {'read': bool(a['can_read']), 'write': bool(a['can_write'])}
    return render_template('univer_acl.html', room=room,
                           users=_active_users(), acl=acl,
                           is_manager=_is_manager(), is_guest=_is_guest())


@bp.route('/univer/<int:rid>/rename', methods=['POST'])
def rename_room(rid):
    """重命名共享表格（平台管理员 / 管理员 / 创建者本人）"""
    room = _get_room(rid)
    if not room:
        flash('共享表格不存在或已被删除', 'error')
        return redirect(url_for('univer_sheet.index'))
    cur = _username()
    if not _can_manage(room, cur):
        flash('无权限：仅创建者/管理员可重命名', 'error')
        return redirect(url_for('univer_sheet.index'))
    name = (request.form.get('name') or '').strip()
    db = get_db()
    if not name:
        flash('请输入新名称', 'error')
    elif not ROOM_NAME_RE.match(name):
        flash('名称限 1-50 个汉字/字母/数字/下划线/短横线，且不含空格或特殊符号', 'error')
    elif db.execute('SELECT id FROM univer_rooms WHERE name=? AND id<>?', (name, rid)).fetchone():
        flash('已存在同名共享表格「%s」，请换一个名称' % name, 'error')
    else:
        old = room['name']
        try:
            db.execute('UPDATE univer_rooms SET name=? WHERE id=?', (name, rid))
            db.commit()
            log_operation('共享信息列表', '重命名表格', '「%s」→「%s」(id=%s)' % (old, name, rid), cur)
            flash('已重命名为「%s」' % name, 'ok')
        except Exception as e:
            db.rollback()
            flash('重命名失败：%s' % e, 'error')
    return redirect(url_for('univer_sheet.index'))


@bp.route('/univer/<int:rid>/delete', methods=['POST'])
def delete_room(rid):
    """删除共享表格（管理员/平台管理员/创建者）→ 进回收站（软删，可恢复）"""
    room = _get_room(rid, include_deleted=True)
    if not room:
        flash('共享表格不存在', 'error')
        return redirect(url_for('univer_sheet.index'))
    if not _can_manage(room):
        return abort(403, description='仅创建者或管理员可删除')
    db = get_db()
    now = None
    try:
        from datetime import datetime
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        now = None
    db.execute('UPDATE univer_rooms SET deleted=1, deleted_at=?, deleted_by=? WHERE id=?',
               (now, _username(), rid))
    db.commit()
    log_operation('共享信息列表', '删除共享表格(入回收站)',
                  f'删除「{room["name"]}」(id={rid})，已入回收站', _username())
    flash(f'共享表格「{room["name"]}」已删除，可在回收站恢复', 'ok')
    return redirect(url_for('univer_sheet.index'))


# ------------------------------------------------------------ 回收站 ----

@bp.route('/univer/recycle')
def recycle():
    """回收站：列出已删除表格，支持恢复 / 彻底删除"""
    if _is_guest():
        abort(403, description='访客不能访问回收站')
    _init_tables()
    rows = get_db().execute(
        'SELECT id,name,description,created_by,created_at,updated_at,updated_by,version,'
        'deleted_at,deleted_by,acl_mode FROM univer_rooms WHERE deleted=1 '
        'ORDER BY deleted_at DESC, id DESC'
    ).fetchall()
    rooms = rows if _is_manager() else [r for r in rows if (r['created_by'] or '') == _username()]
    return render_template('univer_recycle.html', rooms=rooms,
                           is_manager=_is_manager(),
                           is_guest=False,
                           username=_username())


@bp.route('/univer/<int:rid>/restore', methods=['POST'])
def restore_room(rid):
    """从回收站恢复表格（管理员/平台管理员/原创建者）"""
    room = _get_room(rid, include_deleted=True)
    if not room:
        flash('共享表格不存在', 'error')
        return redirect(url_for('univer_sheet.recycle'))
    if room['deleted'] != 1:
        flash('该表格不在回收站中', 'error')
        return redirect(url_for('univer_sheet.recycle'))
    if not _can_manage(room):
        return abort(403, description='仅创建者或管理员可恢复')
    db = get_db()
    # 若存在同名未删除表格（极端情况：恢复前有人新建同名），则改名避免 UNIQUE 冲突
    dup = db.execute(
        'SELECT id FROM univer_rooms WHERE name=? AND deleted=0 AND id<>?',
        (room['name'], rid)).fetchone()
    if dup:
        db.execute('UPDATE univer_rooms SET name=? WHERE id=?',
                   (room['name'] + '（恢复）', rid))
    db.execute('UPDATE univer_rooms SET deleted=0, deleted_at=NULL, deleted_by=NULL WHERE id=?', (rid,))
    db.commit()
    log_operation('共享信息列表', '恢复共享表格', f'恢复「{room["name"]}」(id={rid})', _username())
    flash(f'共享表格「{room["name"]}」已恢复', 'ok')
    return redirect(url_for('univer_sheet.recycle'))


@bp.route('/univer/<int:rid>/purge', methods=['POST'])
def purge_room(rid):
    """彻底删除（物理 DELETE，不可恢复）——仅管理员/平台管理员"""
    room = _get_room(rid, include_deleted=True)
    if not room:
        flash('共享表格不存在', 'error')
        return redirect(url_for('univer_sheet.recycle'))
    if not _is_manager():
        return abort(403, description='仅管理员可彻底删除')
    db = get_db()
    db.execute('DELETE FROM univer_room_acl WHERE room_id=?', (rid,))
    db.execute('DELETE FROM univer_rooms WHERE id=?', (rid,))
    db.commit()
    log_operation('共享信息列表', '彻底删除共享表格',
                  f'彻底删除「{room["name"]}」(id={rid})', _username())
    flash(f'共享表格「{room["name"]}」已彻底删除（不可恢复）', 'ok')
    return redirect(url_for('univer_sheet.recycle'))


# ------------------------------------------------------------ 数据 API ----

@bp.route('/univer/<int:rid>/state')
def get_state(rid):
    """获取表格最新快照（Univer Workbook JSON）与版本号（前端轮询用）"""
    room = _get_room(rid, need_state=True)
    if not room or not _can_read(room):
        return jsonify({'ok': 0, 'error': 'not_found'})
    return jsonify({
        'ok': 1,
        'id': room['id'],
        'name': room['name'],
        'version': room['version'],
        'updated_at': room['updated_at'],
        'updated_by': room['updated_by'],
        'state': room['state'] or '',
    })


@bp.route('/univer/<int:rid>/save', methods=['POST'])
def save_state(rid):
    """保存整表快照（前端防抖提交 Univer Workbook JSON 全文）。

    乐观锁：base_version 与服务端 version 不一致时返回 conflict，
    由前端提示用户手动同步，避免无声覆盖他人编辑。
    """
    room = _get_room(rid, need_state=True)
    if not room:
        return jsonify({'ok': 0, 'error': 'not_found'})
    if not _can_write(room):
        return jsonify({'ok': 0, 'error': 'readonly', 'msg': '只读权限，不能保存'}), 403
    data = request.get_json(force=True, silent=True) or {}
    state = data.get('state') or ''
    if isinstance(state, str) and len(state.encode('utf-8')) > MAX_STATE_BYTES:
        return jsonify({'ok': 0, 'error': 'too_large',
                        'msg': '表格内容超过 12MB 上限，请精简后保存'})
    if not isinstance(state, str):
        return jsonify({'ok': 0, 'error': 'bad_state'})

    base_version = data.get('base_version')
    db = get_db()
    cur = _username()
    if base_version is not None:
        try:
            base_version = int(base_version)
        except (TypeError, ValueError):
            base_version = None
        if base_version is not None and base_version != room['version']:
            return jsonify({'ok': 0, 'conflict': 1,
                            'version': room['version'],
                            'msg': '他人已更新（v%d），请同步后再保存' % room['version']})

    new_version = room['version'] + 1
    now = None
    try:
        from datetime import datetime
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        now = None
    if base_version is not None:
        # 乐观锁原子化：条件更新（WHERE version=base_version），并发下仅一个请求命中，
        # 其余 rowcount=0 判定冲突，杜绝「校验-更新」分离导致的无声覆盖
        c = db.execute(
            'UPDATE univer_rooms SET state=?, version=?, updated_at=COALESCE(?, updated_at), '
            'updated_by=? WHERE id=? AND version=?',
            (state, new_version, now, cur, rid, base_version))
        if c.rowcount == 0:
            fresh = _get_room(rid, need_state=True)
            db.rollback()
            fv = fresh['version'] if fresh else new_version
            return jsonify({'ok': 0, 'conflict': 1,
                            'version': fv,
                            'msg': '他人已更新（v%d），请同步后再保存' % fv})
    else:
        db.execute(
            'UPDATE univer_rooms SET state=?, version=?, updated_at=COALESCE(?, updated_at), '
            'updated_by=? WHERE id=?',
            (state, new_version, now, cur, rid))
    db.commit()
    log_operation('共享信息列表', '保存表格', f'保存「{room["name"]}」(id={rid}) v{new_version}', cur)
    return jsonify({'ok': 1, 'version': new_version, 'updated_at': now})

# ------------------------------------------------------------ 导出 ----



def _snapshot_to_matrix(state):
    """把 Univer Workbook 快照 JSON 转成 (rows, cols, matrix) 矩阵。

    matrix[r][c] = 单元格显示值（v 字段或公式结果），r/c 均为 0 起整数。
    v12.7.9：畸形快照/空快照统一返回 (rows, -1)，不再抛异常（空表导出 CSV 500）。
    """
    try:
        snap = json.loads(state) if state else None
    except Exception:
        snap = None
    if not snap or not isinstance(snap, dict):
        return [], -1
    sheets = snap.get('sheets')
    if not isinstance(sheets, dict) or not sheets:
        return [], -1
    first_sheet = None
    for _k, _s in sheets.items():
        first_sheet = _s
        break
    cell_data = (first_sheet or {}).get('cellData')
    if not isinstance(cell_data, dict):
        return [], -1
    rows, cols = [], []
    max_r, max_c = -1, -1
    for rk, row_map in cell_data.items():
        if not isinstance(row_map, dict):
            continue
        try:
            r = int(rk)
        except Exception:
            continue
        for ck, cell in row_map.items():
            try:
                c = int(ck)
            except Exception:
                continue
            v = _cell_text(cell)
            if v is None and (cell or {}).get('s'):
                v = ''
            if v is None:
                continue
            while len(rows) <= r:
                rows.append({})
            rows[r][c] = v
            if r > max_r:
                max_r = r
            if c > max_c:
                max_c = c
    if max_r < 0:
        return rows, -1
    return rows, max_c


def _seg_text(seg):
    """从富文本段中提取文本（v12.7.8 补全 Univer 真实结构：body.dataStream）。

    Univer 单元格富文本段落实际结构为
    {'type':'document','body':{'dataStream':'第一行\\r\\n第二行\\r\\n', ...}}，
    此前只取 t/v，导致这类单元格导出 Excel / 供 AI 读取时内容整体丢失。
    同时兼容简化结构（str / {'t':..} / {'v':..} / 嵌套段）。
    """
    if seg is None:
        return ''
    if isinstance(seg, str):
        return seg
    if isinstance(seg, (int, float)):
        return str(seg)
    if not isinstance(seg, dict):
        return ''
    body = seg.get('body')
    if isinstance(body, dict):
        ds = body.get('dataStream')
        if ds:
            # 原样返回（含段尾 \r\n）；由 _cell_text 对最终结果统一去尾部换行，
            # 多段拼接时段间换行得以保留（v12.7.9）
            return ds
        t = body.get('t')
        if t:
            return t
        if body.get('children'):
            return ''.join(_seg_text(ch) for ch in body['children'])
    t = seg.get('t')
    if t:
        return t
    v = seg.get('v')
    if v is not None:
        return str(v)
    sub = seg.get('p')
    if isinstance(sub, list):
        return ''.join(_seg_text(x) for x in sub)
    if isinstance(sub, dict):
        return _seg_text(sub)
    return ''


def _cell_text(cell):
    """单元格显示文本（v12.7.6 修复换行内容缺失；v12.7.8 补 dataStream 富文本；
    v12.7.9 多段拼接保留段间换行）：
    优先取 v；v 为空但存在富文本段落 p 时（Univer 中带换行/粘贴内容常存于此），
    从段落中提取文本拼接，避免导出 Excel / AI 读取时内容整体丢失。
    """
    if not cell or not isinstance(cell, dict):
        return None
    v = cell.get('v')
    if v is not None:
        return v
    p = cell.get('p')
    if p is None:
        return None
    if isinstance(p, str):
        return p
    if isinstance(p, (int, float)):
        return str(p)
    if isinstance(p, dict):
        txt = _seg_text(p)
        return txt.rstrip('\r\n') if txt else None
    if isinstance(p, list):
        txt = ''.join(_seg_text(x) for x in p)
        return txt.rstrip('\r\n') if txt else None
    return None


def _cell_to_display(v):
    """单元格值 → 可写入文件的值（数字保持数字、公式结果取 v、True/False 转文本）。

    v12.7.9 防公式注入（OWASP CSV Injection）：以 = + - @ 开头的字符串
    加前缀 '，避免导出文件在 Excel/WPS 打开时被当作公式执行；
    加前缀不影响显示（Excel 打开仍显示原文）。
    """
    if v is None:
        return ''
    if isinstance(v, bool):
        return 'TRUE' if v else 'FALSE'
    if isinstance(v, str) and v and v[0] in '=+-@':
        return "'" + v
    return v


def _snapshot_to_sheets(state):
    """把 Univer 快照转成多工作表结构，供 xlsx 导出完整还原（数据+合并+列宽+行高）。

    返回 [{'name','rows','max_c','merges','col_w','row_h'}]，按快照内顺序。
    """
    try:
        snap = json.loads(state) if state else None
    except Exception:
        snap = None
    if not snap or not isinstance(snap, dict):
        return []
    sheets = snap.get('sheets')
    if not isinstance(sheets, dict) or not sheets:
        return []
    out = []
    for _k, _s in sheets.items():
        if not isinstance(_s, dict):
            continue
        cd = _s.get('cellData')
        if not isinstance(cd, dict) or not cd:
            # 空/畸形 sheet：仍导出空表头，不抛异常
            rows, max_c = {}, -1
        else:
            rows = {}
            max_c = -1
            for rk, row_map in cd.items():
                if not isinstance(row_map, dict):
                    continue
                try:
                    r = int(rk)
                except Exception:
                    continue
                row = {}
                for ck, cell in row_map.items():
                    try:
                        c = int(ck)
                    except Exception:
                        continue
                    v = _cell_text(cell)
                    if v is None and (cell or {}).get('s'):
                        v = ''
                    if v is None:
                        continue
                    row[c] = v
                    if c > max_c:
                        max_c = c
                rows[r] = row
        # 合并区（0-based → Excel 1-based）
        merges = []
        for m in (_s or {}).get('mergeData') or []:
            try:
                merges.append((m['startRow'] + 1, m['endRow'] + 1,
                               m['startColumn'] + 1, m['endColumn'] + 1))
            except Exception:
                continue
        # 列宽 / 行高（像素 → Excel 单位反算）
        col_w = {}
        for ck, d in ((_s or {}).get('columnData') or {}).items():
            try:
                w = (d or {}).get('w')
                if w:
                    col_w[int(ck)] = w
            except Exception:
                continue
        row_h = {}
        for rk, d in ((_s or {}).get('rowData') or {}).items():
            try:
                h = (d or {}).get('h')
                if h:
                    row_h[int(rk)] = h
            except Exception:
                continue
        out.append({
            'name': (_s or {}).get('name') or 'Sheet1',
            'rows': rows, 'max_c': max_c,
            'merges': merges, 'col_w': col_w, 'row_h': row_h,
        })
    return out


@bp.route('/univer/<int:rid>/export')
def export_room(rid):
    """导出表格：fmt=xlsx（默认，openpyxl）或 fmt=csv（UTF-8 BOM）。

    读取服务端最新快照导出，不依赖浏览器端引擎状态。
    """
    room = _get_room(rid, need_state=True)
    if not room or not _can_read(room):
        abort(404, description='共享表格不存在或无权访问')
    fmt = (request.args.get('fmt') or 'xlsx').lower()
    if fmt not in ('xlsx', 'csv'):
        fmt = 'xlsx'
    rows, max_c = _snapshot_to_matrix(room['state'] or '')
    base_name = re.sub(r'[\\/:*?"<>|]', '_', room['name'] or '表格')

    def _encode_disp(v):
        if isinstance(v, (int, float)):
            return v
        return str(v)

    if fmt == 'csv':
        buf = io.StringIO()
        buf.write('\ufeff')  # UTF-8 BOM，Excel 打开中文不乱码
        import csv as _csv
        writer = _csv.writer(buf, lineterminator='\r\n')
        max_row_out = max(len(rows), 1)
        for r in range(max_row_out):
            row_map = rows[r] if r < len(rows) else {}
            line = []
            for c in range(max_c + 1):
                line.append(_encode_disp(_cell_to_display(row_map.get(c, ''))))
            writer.writerow(line)
        data = buf.getvalue().encode('utf-8')
        resp = Response(data, mimetype='text/csv; charset=utf-8')
        resp.headers['Content-Disposition'] = (
            "attachment; filename*=UTF-8''" +
            urllib.parse.quote(base_name + '.csv'))
        return resp

    # xlsx（openpyxl）
    try:
        import openpyxl
        from openpyxl.utils import get_column_letter
    except ImportError:
        # openpyxl 不可用时兜底导出 CSV
        buf = io.StringIO()
        buf.write('\ufeff')
        import csv as _csv
        writer = _csv.writer(buf, lineterminator='\r\n')
        max_row_out = max(len(rows), 1)
        for r in range(max_row_out):
            row_map = rows[r] if r < len(rows) else {}
            writer.writerow([_encode_disp(_cell_to_display(row_map.get(c, '')))
                             for c in range(max_c + 1)])
        data = buf.getvalue().encode('utf-8')
        resp = Response(data, mimetype='text/csv; charset=utf-8')
        resp.headers['Content-Disposition'] = (
            "attachment; filename*=UTF-8''" +
            urllib.parse.quote(base_name + '.csv'))
        return resp

    wb = openpyxl.Workbook()
    wb.remove(wb.active)  # 删除默认空表，按快照逐工作表重建
    sheets_out = _snapshot_to_sheets(room['state'] or '')
    if not sheets_out:
        ws = wb.create_sheet(title='Sheet1')
        ws.cell(row=1, column=1, value='')
    for idx, sh in enumerate(sheets_out):
        ws = wb.create_sheet(title=(sh['name'] or 'Sheet%d' % (idx + 1))[:31])
        rows = sh['rows']
        max_c = sh['max_c']
        max_row_out = (max(rows) + 1) if rows else 1
        for r in range(max_row_out):
            row_map = rows.get(r, {})
            for c in range(max_c + 1):
                v = _cell_to_display(row_map.get(c, ''))
                if v == '':
                    continue
                try:
                    cell = ws.cell(row=r + 1, column=c + 1, value=v)
                except Exception:
                    cell = ws.cell(row=r + 1, column=c + 1, value=str(v))
                # v12.7.6：含换行的单元格打开自动换行显示，避免导出后内容被折叠/截断
                if isinstance(v, str) and '\n' in v:
                    try:
                        from openpyxl.styles import Alignment
                        cell.alignment = Alignment(wrap_text=True, vertical='top')
                    except Exception:
                        pass
        # 合并单元格还原
        for (r1, r2, c1, c2) in sh['merges']:
            try:
                ws.merge_cells(start_row=r1, end_row=r2, start_column=c1, end_column=c2)
            except Exception:
                pass
        # 列宽还原（px → Excel 字符宽：width = (w-5)/7）
        for c, w in sh['col_w'].items():
            try:
                ws.column_dimensions[get_column_letter(c + 1)].width = max(round((w - 5) / 7, 1), 3)
            except Exception:
                pass
        # 行高还原（px → Excel 单位：height = h*3/4）
        for r, h in sh['row_h'].items():
            try:
                ws.row_dimensions[r + 1].height = max(round(h * 3 / 4, 1), 10)
            except Exception:
                pass
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    resp = send_file(out, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     as_attachment=False, download_name=base_name + '.xlsx')
    resp.headers['Content-Disposition'] = (
        "attachment; filename*=UTF-8''" +
        urllib.parse.quote(base_name + '.xlsx'))
    return resp


def _summary_for_ai(db, max_chars=6000, username=None, role=None):
    rows = db.execute(
        'SELECT id,name,state,version,updated_at,updated_by,created_by,acl_mode FROM univer_rooms '
        'WHERE deleted=0 ORDER BY COALESCE(updated_at, created_at) DESC, id DESC').fetchall()
    rooms = [r for r in rows if _can_read(r, username, role)]
    if not rooms:
        return '【共享信息列表】共 0 张'
    lines = ['【共享信息列表】共 %d 张：' % len(rooms)]
    budget_total = max_chars
    base = max(300, budget_total // max(len(rooms), 1))
    for room in rooms:
        rows_out = []
        max_row = -1
        max_col = -1
        try:
            snap = json.loads(room['state']) if room['state'] else None
        except Exception:
            snap = None
        if snap and isinstance(snap, dict) and snap.get('sheets'):
            sheets = snap['sheets']
            first_sheet = None
            for _k, _s in sheets.items():
                first_sheet = _s
                break
            cell_data = (first_sheet or {}).get('cellData') or {}
            for rk, row_map in cell_data.items():
                try:
                    r = int(rk)
                except Exception:
                    continue
                for ck, cell in row_map.items():
                    try:
                        c = int(ck)
                    except Exception:
                        continue
                    v = (cell or {}).get('v')
                    if v is None and (cell or {}).get('s'):
                        v = ''
                    if v is not None:
                        col_letter = ''
                        n = c + 1
                        while n:
                            n, rem = divmod(n - 1, 26)
                            col_letter = chr(65 + rem) + col_letter
                        rows_out.append('%s%d=%s' % (col_letter, r + 1, v))
                        if r > max_row:
                            max_row = r
                        if c > max_col:
                            max_col = c
        t = (room['updated_at'] or '')
        meta = '表「%s」（房间#%d，v%d' % (room['name'], room['id'], room['version'])
        if t:
            meta += '，%s更新' % t[5:16]
        if room['updated_by']:
            meta += '·%s' % room['updated_by']
        meta += '，%d×%d）' % (max_row + 1 if max_row >= 0 else 0, max_col + 1 if max_col >= 0 else 0)
        if not rows_out:
            lines.append('  · %s（空白表，无数据）' % meta)
            continue
        budget = base
        chunk = '  · ' + meta
        for item in rows_out:
            add = '；' + item
            if len(chunk.encode('utf-8')) + len(add.encode('utf-8')) > budget:
                chunk += '…（余略）'
                break
            chunk += add
        lines.append(chunk)
    return '\n'.join(lines)


# 插件规范：blueprint 别名（插件加载器要求）
blueprint = bp


# ---------------------------------------------------------------- 全局搜索契约
def global_search(q, username):
    """共享信息列表搜索（房间名称/说明/创建人）。"""
    q = (q or '').strip()
    if len(q) < 2:
        return []
    _init_tables()
    out = []
    _qc, _qa = listkit.like_any(q, ['name', 'description', 'created_by'])
    try:
        for r in get_db().execute(
                'SELECT id,name,description,created_by,updated_at,acl_mode FROM univer_rooms '
                'WHERE deleted=0 AND %s '
                'ORDER BY COALESCE(updated_at,created_at) DESC LIMIT 20' % _qc, tuple(_qa)):
            if not _can_read(r, username):
                continue
            out.append({
                'type': '共享信息列表',
                'title': r['name'] or ('表格 #%s' % r['id']),
                'subtitle': ' · '.join(x for x in ((r['description'] or '')[:60],
                                                   ('创建人 ' + (r['created_by'] or '')) if r['created_by'] else '') if x),
                'url': '/univer/%d/' % r['id'],
            })
            if len(out) >= 6:
                break
    except Exception:
        pass
    return out
