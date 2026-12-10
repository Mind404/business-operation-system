# -*- coding: utf-8 -*-
"""数据开放接口（v17.8.23.0）

给内部 AI 分析、报表工具和外部脚本提供只读数据出口。五个业务插件各有一组
数据集，字段统一成扁平 JSON，不用再理解各插件的内部表结构。

鉴权：已登录会话（浏览器内直接调）或请求头 X-API-Key / Authorization: Bearer。
Key 首次启动自动生成，落在 app/data/open_api_key.txt，平台管理员可在
/admin/open-api 查看与重置。所有接口只读，不提供写入动作。
"""
import json
import os
import secrets
import sqlite3
from datetime import datetime

from flask import Blueprint, current_app, jsonify, request, session

def _app_version():
    try:
        from config import APP_VERSION as _v
        return _v
    except Exception:
        return current_app.config.get('APP_VERSION', '')


bp = Blueprint('open_api', __name__, url_prefix='/api/open/v1')

LIMIT_DEFAULT = 200
LIMIT_MAX = 2000


# ------------------------------------------------------------------ 基础工具
def _key_path():
    return os.path.join(current_app.root_path, 'data', 'open_api_key.txt')


def api_key():
    path = _key_path()
    try:
        if os.path.exists(path):
            value = (open(path, encoding='utf-8').read() or '').strip()
            if value:
                return value
    except Exception:
        pass
    value = 'bops_' + secrets.token_urlsafe(24)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(value)
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
    except Exception:
        pass
    return value


def regenerate_key():
    path = _key_path()
    value = 'bops_' + secrets.token_urlsafe(24)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(value)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    return value


def _authorized():
    if session.get('username'):
        return True
    token = (request.headers.get('X-API-Key') or '').strip()
    if not token:
        auth = (request.headers.get('Authorization') or '').strip()
        if auth.lower().startswith('bearer '):
            token = auth[7:].strip()
    if not token:
        token = (request.args.get('key') or '').strip()
    expected = api_key()
    return bool(token and expected and secrets.compare_digest(token, expected))


def _guard():
    if _authorized():
        return None
    body = {'error': 'unauthorized',
            'message': '需要登录会话或 X-API-Key。Key 在 app/data/open_api_key.txt，管理员可在 /admin/open-api 查看。'}
    resp = jsonify(body)
    resp.status_code = 401
    resp.headers['WWW-Authenticate'] = 'Bearer'
    return resp


def _paging():
    try:
        limit = int(request.args.get('limit') or LIMIT_DEFAULT)
    except Exception:
        limit = LIMIT_DEFAULT
    try:
        offset = int(request.args.get('offset') or 0)
    except Exception:
        offset = 0
    limit = max(1, min(LIMIT_MAX, limit))
    offset = max(0, offset)
    return limit, offset


def _conn(path):
    con = sqlite3.connect(path, timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def _plugin_db(name):
    from plugin_system import get_plugin_db
    return get_plugin_db(name)


def _main_db():
    return _conn(current_app.config['DATABASE'])


def _value(row, key, default=''):
    try:
        v = row[key]
        return default if v is None else v
    except Exception:
        return default


def _users():
    out = {}
    try:
        con = _main_db()
        for u in con.execute('SELECT username, display_name FROM users'):
            out[(u['username'] or '').strip()] = (u['display_name'] or u['username'] or '').strip()
        con.close()
    except Exception:
        pass
    return out


def _disp(name, users):
    raw = (name or '').strip()
    if not raw:
        return ''
    if raw in users:
        return users[raw]
    # 逗号/顿号分隔的多人
    parts = [p.strip() for p in raw.replace('，', ',').replace('、', ',').split(',') if p.strip()]
    if len(parts) > 1:
        return '、'.join([users.get(p, p) for p in parts])
    return raw


def _like_filter(sql, args, q, columns):
    q = (q or '').strip()
    if not q:
        return sql, args
    clause = ' OR '.join(['%s LIKE ?' % c for c in columns])
    sql += (' AND (' if ' WHERE ' in sql.upper() else ' WHERE (') + clause + ')'
    args = list(args) + ['%%%s%%' % q] * len(columns)
    return sql, args


def _unwrap(fn):
    """统一错误出口：任何数据源异常都返回 500 + 可读原因，不吐堆栈。"""
    def inner(*a, **kw):
        denied = _guard()
        if denied is not None:
            return denied
        try:
            return fn(*a, **kw)
        except Exception as exc:
            current_app.logger.exception('open api failed: %s', exc)
            resp = jsonify({'error': 'query_failed', 'message': str(exc)[:300]})
            resp.status_code = 500
            return resp
    inner.__name__ = fn.__name__
    return inner


def _envelope(dataset, items, total=None, extra=None):
    limit, offset = _paging()
    body = {
        'dataset': dataset,
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'limit': limit,
        'offset': offset,
        'total': len(items) if total is None else total,
        'count': len(items),
        'items': items,
    }
    if extra:
        body.update(extra)
    return jsonify(body)


# ------------------------------------------------------------------ 数据集
@bp.route('/health')
def health():
    return jsonify({'ok': True, 'version': _app_version(),
                    'datasets': ['demand_orders', 'demand_timeline', 'test_campaigns', 'test_rounds',
                                 'test_cases', 'defects', 'versions', 'wbs_projects', 'wbs_tasks', 'sheets']})


@bp.route('/meta')
def meta():
    denied = _guard()
    if denied is not None:
        return denied
    DATASETS = {
        'demand_orders': ['id', 'no', 'title', 'product', 'status', 'priority', 'owner_name', 'version', 'closed', 'created_at'],
        'demand_timeline': ['order', 'steps', 'timeline'],
        'test_campaigns': ['id', 'name', 'product', 'version', 'status', 'owner_name', 'rounds', 'defects'],
        'test_rounds': ['campaign', 'round', 'status', 'conclusion', 'waiver_note', 'open_defects_at_complete'],
        'test_cases': ['code', 'title', 'module', 'priority', 'case_type', 'status'],
        'defects': ['number', 'description', 'severity', 'status', 'assignee_name', 'campaign', 'version'],
        'versions': ['version', 'product', 'status', 'freeze_date', 'release_date', 'release_review_status', 'demand_count'],
        'wbs_projects': ['id', 'name', 'product', 'version', 'status', 'approval_status', 'owner_name'],
        'wbs_tasks': ['project', 'code', 'name', 'parent_code', 'depth', 'status', 'progress', 'owner_name', 'plan_start', 'plan_end'],
        'sheets': ['id', 'name', 'description', 'updated_at', 'content_url'],
    }
    data = {'version': _app_version(),
            'auth': '会话登录，或请求头 X-API-Key / Authorization: Bearer <key>',
            'conventions': {'limit': '1..2000，默认 200', 'offset': '默认 0',
                            'filters': 'q、product、status、version、owner、since（YYYY-MM-DD）',
                            'envelope': 'dataset / generated_at / limit / offset / total / count / items'},
            'datasets': [{'name': k, 'fields': v} for k, v in DATASETS.items()]}
    return jsonify(data)


@bp.route('/demand_orders')
@_unwrap
def demand_orders():
    limit, offset = _paging()
    status = (request.args.get('status') or '').strip()
    product = (request.args.get('product') or '').strip()
    owner = (request.args.get('owner') or '').strip()
    version = (request.args.get('version') or '').strip()
    since = (request.args.get('since') or '').strip()
    sql = 'SELECT * FROM demand_order_orders WHERE 1=1'
    args = []
    if status:
        sql += ' AND status=?'
        args.append(status)
    if product:
        sql += ' AND product_code=?'
        args.append(product)
    if owner:
        sql += ' AND (owner=? OR proposer=?)'
        args += [owner, owner]
    if version:
        sql += ' AND version_no=?'
        args.append(version)
    if since:
        sql += ' AND COALESCE(updated_at, created_at) >= ?'
        args.append(since)
    sql, args = _like_filter(sql, args, request.args.get('q'),
                             ['no', 'title', 'customer_name', 'description', 'acceptance'])
    total_con = _plugin_db('demand_order')
    total = total_con.execute(sql.replace('SELECT * FROM', 'SELECT COUNT(*) FROM', 1), args).fetchone()[0]
    rows = total_con.execute(sql + ' ORDER BY id DESC LIMIT ? OFFSET ?', args + [limit, offset]).fetchall()
    total_con.close()
    users = _users()
    products = {}
    try:
        vp = _plugin_db('version_plan')
        for p in vp.execute('SELECT code, name FROM version_plan_products'):
            products[p['code']] = p['name'] or p['code']
        vp.close()
    except Exception:
        pass
    items = []
    for r in rows:
        closed = (_value(r, 'status')) in ('已发布', '已关闭')
        items.append({
            'id': r['id'], 'no': _value(r, 'no'), 'title': _value(r, 'title'),
            'product': _value(r, 'product_code'), 'product_name': products.get(_value(r, 'product_code'), ''),
            'status': _value(r, 'status'), 'priority': _value(r, 'priority'),
            'demand_type': _value(r, 'demand_type'), 'source': _value(r, 'source'),
            'customer': _value(r, 'customer_name'),
            'owner': _value(r, 'owner'), 'owner_name': _disp(_value(r, 'owner'), users),
            'confirmer_name': _disp(_value(r, 'confirmer'), users),
            'scheme_owner_name': _disp(_value(r, 'scheme_owner'), users),
            'test_plan_owner_name': _disp(_value(r, 'test_plan_owner'), users),
            'version': _value(r, 'version_no'), 'level': _value(r, 'level'),
            'review_result': _value(r, 'review_result'),
            'expected_date': _value(r, 'expected_date'), 'complete_date': _value(r, 'complete_date'),
            'closed': closed,
            'created_at': _value(r, 'created_at'), 'updated_at': _value(r, 'updated_at'),
            'description': _value(r, 'description'), 'acceptance': _value(r, 'acceptance'),
        })
    return _envelope('demand_orders', items, total)


@bp.route('/demand_orders/<int:order_id>/timeline')
@_unwrap
def demand_timeline(order_id):
    con = _plugin_db('demand_order')
    row = con.execute('SELECT * FROM demand_order_orders WHERE id=?', (order_id,)).fetchone()
    if not row:
        con.close()
        resp = jsonify({'error': 'not_found', 'message': '需求不存在'})
        resp.status_code = 404
        return resp
    steps = []
    for s in con.execute('SELECT * FROM demand_order_steps WHERE order_id=? ORDER BY id', (order_id,)):
        try:
            payload = json.loads(_value(s, 'payload_json', '{}') or '{}')
        except Exception:
            payload = {}
        steps.append({'step': _value(s, 'step_name') or _value(s, 'action'),
                      'status': _value(s, 'approval_status'),
                      'submitter': _value(s, 'submitter'),
                      'approvers': _value(s, 'approvers'),
                      'note': _value(s, 'decision_note'),
                      'payload': payload,
                      'created_at': _value(s, 'created_at'), 'completed_at': _value(s, 'completed_at')})
    timeline = [{'action': _value(t, 'action'), 'detail': _value(t, 'detail'),
                 'operator': _value(t, 'operator'), 'at': _value(t, 'created_at')}
                for t in con.execute('SELECT * FROM demand_order_timeline WHERE order_id=? ORDER BY id', (order_id,))]
    con.close()
    return jsonify({'dataset': 'demand_timeline', 'order': {
        'id': row['id'], 'no': _value(row, 'no'), 'title': _value(row, 'title'),
        'status': _value(row, 'status'), 'version': _value(row, 'version_no')},
        'steps': steps, 'timeline': timeline})


@bp.route('/test_campaigns')
@_unwrap
def test_campaigns():
    limit, offset = _paging()
    product = (request.args.get('product') or '').strip()
    status = (request.args.get('status') or '').strip()
    sql = 'SELECT * FROM qt_campaigns WHERE 1=1'
    args = []
    if product:
        sql += ' AND product_code=?'
        args.append(product)
    if status:
        sql += ' AND status=?'
        args.append(status)
    sql, args = _like_filter(sql, args, request.args.get('q'),
                             ['name', 'product_code', 'target_version', 'description'])
    con = _plugin_db('quality_testing')
    total = con.execute(sql.replace('SELECT * FROM', 'SELECT COUNT(*) FROM', 1), args).fetchone()[0]
    rows = con.execute(sql + ' ORDER BY id DESC LIMIT ? OFFSET ?', args + [limit, offset]).fetchall()
    # 每个任务聚合轮次与缺陷数
    agg = {}
    for r in con.execute('SELECT campaign_id, COUNT(*) AS rounds FROM qt_rounds GROUP BY campaign_id'):
        agg.setdefault(r['campaign_id'], {})['rounds'] = r['rounds']
    for r in con.execute('SELECT campaign_id, COUNT(*) AS bugs FROM qt_defects GROUP BY campaign_id'):
        agg.setdefault(r['campaign_id'], {})['defects'] = r['bugs']
    con.close()
    users = _users()
    items = [{'id': r['id'], 'name': _value(r, 'name'), 'product': _value(r, 'product_code'),
              'version': _value(r, 'target_version'), 'status': _value(r, 'status'),
              'owner_name': _disp(_value(r, 'owner'), users),
              'plan_release_date': _value(r, 'plan_release_date'),
              'rounds': agg.get(r['id'], {}).get('rounds', 0),
              'defects': agg.get(r['id'], {}).get('defects', 0),
              'created_at': _value(r, 'created_at'), 'updated_at': _value(r, 'updated_at')}
             for r in rows]
    return _envelope('test_campaigns', items, total)


@bp.route('/test_rounds')
@_unwrap
def test_rounds():
    limit, offset = _paging()
    cid = request.args.get('campaign', type=int)
    sql = ('SELECT r.*, c.name AS campaign_name, c.product_code, c.target_version '
           'FROM qt_rounds r LEFT JOIN qt_campaigns c ON c.id=r.campaign_id WHERE 1=1')
    args = []
    if cid:
        sql += ' AND r.campaign_id=?'
        args.append(cid)
    con = _plugin_db('quality_testing')
    total = con.execute(sql.replace('SELECT r.*, c.name AS campaign_name, c.product_code, c.target_version',
                                    'SELECT COUNT(*)', 1), args).fetchone()[0]
    rows = con.execute(sql + ' ORDER BY r.id DESC LIMIT ? OFFSET ?', args + [limit, offset]).fetchall()
    con.close()
    items = [{'id': r['id'], 'campaign_id': _value(r, 'campaign_id'), 'campaign': _value(r, 'campaign_name'),
              'product': _value(r, 'product_code'), 'target_version': _value(r, 'target_version'),
              'round': _value(r, 'name'), 'iteration': _value(r, 'iteration_no'),
              'version': _value(r, 'version_no'), 'status': _value(r, 'status'),
              'conclusion': _value(r, 'conclusion'), 'waiver_note': _value(r, 'waiver_note'),
              'open_defects_at_complete': _value(r, 'open_defects_at_complete'),
              'start_date': _value(r, 'start_date'), 'end_date': _value(r, 'end_date'),
              'completed_at': _value(r, 'completed_at')}
             for r in rows]
    return _envelope('test_rounds', items, total)


@bp.route('/test_cases')
@_unwrap
def test_cases():
    limit, offset = _paging()
    cid = request.args.get('campaign', type=int)
    sql = 'SELECT * FROM qt_cases WHERE deleted_at IS NULL'
    args = []
    if cid:
        sql += ' AND campaign_id=?'
        args.append(cid)
    sql, args = _like_filter(sql, args, request.args.get('q'), ['code', 'title', 'module', 'steps'])
    con = _plugin_db('quality_testing')
    total = con.execute(sql.replace('SELECT * FROM', 'SELECT COUNT(*) FROM', 1), args).fetchone()[0]
    rows = con.execute(sql + ' ORDER BY id DESC LIMIT ? OFFSET ?', args + [limit, offset]).fetchall()
    con.close()
    items = [{'id': r['id'], 'campaign_id': _value(r, 'campaign_id'), 'code': _value(r, 'code'),
              'title': _value(r, 'title'), 'module': _value(r, 'module'),
              'priority': _value(r, 'priority'), 'case_type': _value(r, 'case_type'),
              'status': _value(r, 'status'), 'requirement': _value(r, 'requirement_title'),
              'steps': _value(r, 'steps'), 'expected': _value(r, 'expected')}
             for r in rows]
    return _envelope('test_cases', items, total)


@bp.route('/defects')
@_unwrap
def defects():
    limit, offset = _paging()
    product = (request.args.get('product') or '').strip()
    status = (request.args.get('status') or '').strip()
    version = (request.args.get('version') or '').strip()
    since = (request.args.get('since') or '').strip()
    sql = ('SELECT d.*, c.name AS campaign_name, c.product_code, c.target_version '
           'FROM qt_defects d LEFT JOIN qt_campaigns c ON c.id=d.campaign_id WHERE 1=1')
    args = []
    if status:
        sql += ' AND d.status=?'
        args.append(status)
    if product:
        sql += ' AND c.product_code=?'
        args.append(product)
    if version:
        sql += ' AND (c.target_version=? OR d.found_version=?)'
        args += [version, version]
    if since:
        sql += ' AND d.created_at >= ?'
        args.append(since)
    sql, args = _like_filter(sql, args, request.args.get('q'),
                             ['d.description', 'd.bug_no', 'd.reproduce_steps'])
    con = _plugin_db('quality_testing')
    total = con.execute(sql.replace('SELECT d.*, c.name AS campaign_name, c.product_code, c.target_version',
                                    'SELECT COUNT(*)', 1), args).fetchone()[0]
    rows = con.execute(sql + ' ORDER BY d.id DESC LIMIT ? OFFSET ?', args + [limit, offset]).fetchall()
    con.close()
    users = _users()
    items = [{'id': r['id'], 'number': _value(r, 'bug_no') or ('DO-%04d' % r['id']),
              'description': _value(r, 'description'), 'severity': _value(r, 'severity'),
              'priority': _value(r, 'priority'), 'defect_type': _value(r, 'defect_type'),
              'status': _value(r, 'status'), 'assignee_name': _disp(_value(r, 'assignee'), users),
              'campaign': _value(r, 'campaign_name'), 'product': _value(r, 'product_code'),
              'version': _value(r, 'found_version') or _value(r, 'target_version'),
              'reproduce_steps': _value(r, 'reproduce_steps'),
              'expected': _value(r, 'expected_result'), 'actual': _value(r, 'actual_result'),
              'resolution': _value(r, 'resolution'), 'zentao_url': _value(r, 'zentao_url'),
              'created_at': _value(r, 'created_at'), 'updated_at': _value(r, 'updated_at')}
             for r in rows]
    return _envelope('defects', items, total)


@bp.route('/versions')
@_unwrap
def versions():
    limit, offset = _paging()
    product = (request.args.get('product') or '').strip()
    status = (request.args.get('status') or '').strip()
    sql = ('SELECT v.*, p.name AS product_name FROM version_plan_versions v '
           'LEFT JOIN version_plan_products p ON p.code=v.product_code WHERE 1=1')
    args = []
    if product:
        sql += ' AND v.product_code=?'
        args.append(product)
    if status:
        sql += ' AND v.status=?'
        args.append(status)
    sql, args = _like_filter(sql, args, request.args.get('q'), ['v.version_no', 'v.modules', 'v.regression_scope'])
    con = _plugin_db('version_plan')
    total = con.execute(sql.replace('SELECT v.*, p.name AS product_name', 'SELECT COUNT(*)', 1), args).fetchone()[0]
    rows = con.execute(sql + ' ORDER BY v.id DESC LIMIT ? OFFSET ?', args + [limit, offset]).fetchall()
    demand_count = {}
    try:
        for r in con.execute('SELECT version_no, COUNT(*) AS n FROM version_plan_demands GROUP BY version_no'):
            demand_count[r['version_no']] = r['n']
    except Exception:
        pass
    con.close()
    items = [{'id': r['id'], 'version': _value(r, 'version_no'), 'product': _value(r, 'product_code'),
              'product_name': _value(r, 'product_name'), 'status': _value(r, 'status'),
              'vtype': _value(r, 'vtype'), 'base_version': _value(r, 'base_version_no'),
              'freeze_date': _value(r, 'freeze_date'), 'test_date': _value(r, 'test_date'),
              'release_date': _value(r, 'release_date'), 'released_at': _value(r, 'released_at'),
              'frozen_at': _value(r, 'frozen_at'), 'scope_frozen_at': _value(r, 'scope_frozen_at'),
              'release_review_status': _value(r, 'release_review_status'),
              'modules': _value(r, 'modules'), 'demand_count': demand_count.get(_value(r, 'version_no'), 0),
              'created_at': _value(r, 'created_at'), 'updated_at': _value(r, 'updated_at')}
             for r in rows]
    return _envelope('versions', items, total)


@bp.route('/wbs_projects')
@_unwrap
def wbs_projects():
    limit, offset = _paging()
    product = (request.args.get('product') or '').strip()
    status = (request.args.get('status') or '').strip()
    sql = 'SELECT * FROM wbs_projects WHERE 1=1'
    args = []
    if product:
        sql += ' AND product_code=?'
        args.append(product)
    if status:
        sql += ' AND status=?'
        args.append(status)
    sql, args = _like_filter(sql, args, request.args.get('q'), ['name', 'description'])
    con = _main_db()
    total = con.execute(sql.replace('SELECT * FROM', 'SELECT COUNT(*) FROM', 1), args).fetchone()[0]
    rows = con.execute(sql + ' ORDER BY id DESC LIMIT ? OFFSET ?', args + [limit, offset]).fetchall()
    con.close()
    users = _users()
    items = [{'id': r['id'], 'name': _value(r, 'name'), 'product': _value(r, 'product_code'),
              'version': _value(r, 'version_no'), 'status': _value(r, 'status'),
              'approval_status': _value(r, 'approval_status'),
              'owner_name': _disp(_value(r, 'owner'), users),
              'participants_name': _disp(_value(r, 'participants'), users),
              'start_date': _value(r, 'start_date'), 'end_date': _value(r, 'end_date'),
              'created_at': _value(r, 'created_at'), 'updated_at': _value(r, 'updated_at')}
             for r in rows]
    return _envelope('wbs_projects', items, total)


@bp.route('/wbs_tasks')
@_unwrap
def wbs_tasks():
    limit, offset = _paging()
    pid = request.args.get('project', type=int)
    status = (request.args.get('status') or '').strip()
    owner = (request.args.get('owner') or '').strip()
    sql = ('SELECT t.*, p.name AS project_name, pt.wbs_code AS parent_code FROM wbs_tasks t '
           'LEFT JOIN wbs_projects p ON p.id=t.project_id '
           'LEFT JOIN wbs_tasks pt ON pt.id=t.parent_id WHERE 1=1')
    args = []
    if pid:
        sql += ' AND t.project_id=?'
        args.append(pid)
    if status:
        sql += ' AND t.status=?'
        args.append(status)
    if owner:
        sql += ' AND (t.owner=? OR t.collaborators LIKE ?)'
        args += [owner, '%%%s%%' % owner]
    sql, args = _like_filter(sql, args, request.args.get('q'), ['t.name', 't.work_content', 't.deliverable'])
    con = _main_db()
    total = con.execute(sql.replace('SELECT t.*, p.name AS project_name', 'SELECT COUNT(*)', 1), args).fetchone()[0]
    rows = con.execute(sql + ' ORDER BY t.project_id DESC, t.sort_order, t.id LIMIT ? OFFSET ?',
                       args + [limit, offset]).fetchall()
    con.close()
    users = _users()
    items = [{'id': r['id'], 'project_id': _value(r, 'project_id'), 'project': _value(r, 'project_name'),
              'code': _value(r, 'wbs_code'), 'name': _value(r, 'name'),
              # v17.8.25.0：给 AI 分析补上层级信息，便于还原三层以上的父子结构
              'parent_code': _value(r, 'parent_code') or '',
              'depth': (str(_value(r, 'wbs_code') or '').count('.')),
              'parent_id': _value(r, 'parent_id') or 0,
              'status': _value(r, 'status'), 'progress': _value(r, 'progress'),
              'owner_name': _disp(_value(r, 'owner'), users),
              'collaborators_name': _disp(_value(r, 'collaborators'), users),
              'plan_start': _value(r, 'plan_start'), 'plan_end': _value(r, 'plan_end'),
              'deliverable': _value(r, 'deliverable'), 'version': _value(r, 'version_no'),
              'demand_no': _value(r, 'demand_no'), 'updated_at': _value(r, 'updated_at')}
             for r in rows]
    return _envelope('wbs_tasks', items, total)


@bp.route('/sheets')
@_unwrap
def sheets():
    limit, offset = _paging()
    con = _main_db()
    rows = con.execute('SELECT id, name, description, created_by, created_at, updated_at, updated_by, version '
                       'FROM univer_rooms WHERE COALESCE(deleted,0)=0 ORDER BY updated_at DESC LIMIT ? OFFSET ?',
                       (limit, offset)).fetchall()
    total = con.execute('SELECT COUNT(*) FROM univer_rooms WHERE COALESCE(deleted,0)=0').fetchone()[0]
    con.close()
    users = _users()
    items = [{'id': _value(r, 'id'), 'name': _value(r, 'name'), 'description': _value(r, 'description'),
              'created_by_name': _disp(_value(r, 'created_by'), users),
              'updated_by_name': _disp(_value(r, 'updated_by'), users),
              'updated_at': _value(r, 'updated_at'), 'version': _value(r, 'version'),
              'content_url': '/api/open/v1/sheets/%s' % _value(r, 'id')}
             for r in rows]
    return _envelope('sheets', items, total)


def _sheet_rows(state, max_rows=500):
    """把 Univer 快照里的 cellData 拍平成“表头 + 行”的二维数组，供 AI 直接读。"""
    out = []
    sheets = state.get('sheets') or {}
    for sid in state.get('sheetOrder') or list(sheets.keys()):
        sh = sheets.get(sid) or {}
        cells = sh.get('cellData') or {}
        if not cells:
            continue
        header = {}
        for col, cell in (cells.get('0') or {}).items():
            header[int(col)] = (cell or {}).get('v')
        if not header:
            header = {int(c): '' for c in (cells.get('1') or {}).keys()}
        rows = []
        for rk in sorted([int(k) for k in cells.keys() if int(k) > 0])[:max_rows]:
            vals = []
            for col in sorted(header.keys()):
                cell = (cells.get(str(rk)) or {}).get(str(col)) or {}
                vals.append(cell.get('v'))
            row = dict(zip([str(header[c] or ('列%d' % (c + 1))) for c in sorted(header.keys())], vals))
            if any(v not in (None, '') for v in vals):
                rows.append(row)
        out.append({'sheet': sh.get('name') or sid, 'columns': [str(header[c] or ('列%d' % (c + 1))) for c in sorted(header.keys())],
                    'row_count': len(rows), 'rows': rows})
    return out


@bp.route('/sheets/<sheet_id>')
@_unwrap
def sheet_detail(sheet_id):
    con = _main_db()
    row = con.execute('SELECT * FROM univer_rooms WHERE id=?', (sheet_id,)).fetchone()
    con.close()
    if not row:
        resp = jsonify({'error': 'not_found', 'message': '共享信息不存在'})
        resp.status_code = 404
        return resp
    try:
        state = json.loads(_value(row, 'state', '{}') or '{}')
    except Exception:
        state = {}
    tables = _sheet_rows(state)
    limit, offset = _paging()
    for t in tables:
        t['rows'] = t['rows'][offset:offset + limit]
    return jsonify({'dataset': 'sheet', 'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                    'sheet': {'id': _value(row, 'id'), 'name': _value(row, 'name'),
                              'description': _value(row, 'description'), 'updated_at': _value(row, 'updated_at')},
                    'tables': tables})
