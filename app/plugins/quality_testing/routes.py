# -*- coding: utf-8 -*-
"""部门测试（v17.1.8.1 轻量版）

只做最小闭环，先把流程跑通，后续再专门优化：
    选一个已转测版本 → 拉取该版本需求和验收标准 → 逐条标记通过/不通过/阻塞
    → 完成批次 → 写回需求「待验收确认」→ 提示去需求闭环确认、再去版本规划发布评审。

不做用例管理、缺陷管理、外部质量系统对接；这些不在本期范围。
"""
import json
from datetime import datetime

from flask import flash, redirect, render_template, request, session, url_for

from plugin_system import create_plugin_table, get_plugin_db
from plugins.base import make_blueprint

blueprint = make_blueprint('quality_testing', __name__)

PID = 'quality_testing'
L_BATCHES = 'dt_batches'
L_ITEMS = 'dt_items'
_T = {}

RESULTS = ['待测试', '通过', '不通过', '阻塞']
BATCH_OPEN = '测试中'
BATCH_DONE = '测试完成'


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _today():
    return datetime.now().strftime('%Y-%m-%d')


def _me():
    return session.get('username') or ''


def _my_name():
    return session.get('display_name') or session.get('user_name') or _me()


def _is_admin():
    return (session.get('user_role') or session.get('role') or '') in ('admin', 'platform_admin')


def _db():
    return get_plugin_db(PID)


def _t(logical):
    return _T.get(logical, logical)


def _ensure():
    for logical, ddl in [
        (L_BATCHES, '''CREATE TABLE IF NOT EXISTS dt_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_no TEXT DEFAULT '',
            name TEXT DEFAULT '',
            version_no TEXT DEFAULT '',
            product_code TEXT DEFAULT '',
            status TEXT DEFAULT '测试中',
            total INTEGER DEFAULT 0,
            passed INTEGER DEFAULT 0,
            failed INTEGER DEFAULT 0,
            blocked INTEGER DEFAULT 0,
            conclusion TEXT DEFAULT '',
            scope_json TEXT DEFAULT '',
            created_by TEXT DEFAULT '',
            created_at TEXT,
            completed_by TEXT DEFAULT '',
            completed_at TEXT,
            updated_at TEXT)'''),
        (L_ITEMS, '''CREATE TABLE IF NOT EXISTS dt_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            order_id INTEGER DEFAULT 0,
            order_no TEXT DEFAULT '',
            title TEXT DEFAULT '',
            version_no TEXT DEFAULT '',
            acceptance TEXT DEFAULT '',
            test_points TEXT DEFAULT '',
            result TEXT DEFAULT '待测试',
            note TEXT DEFAULT '',
            tested_by TEXT DEFAULT '',
            tested_at TEXT DEFAULT '')'''),
    ]:
        if logical not in _T:
            _T[logical] = create_plugin_table(PID, logical, ddl)
    # 老库补 updated_at：验收退回要能记录作废时间，不能因为缺列静默失败。
    try:
        have = {r[1] for r in _db().execute('PRAGMA table_info(%s)' % _t(L_BATCHES)).fetchall()}
        if 'updated_at' not in have:
            _db().execute('ALTER TABLE %s ADD COLUMN updated_at TEXT' % _t(L_BATCHES))
            _db().commit()
    except Exception:
        pass


def _version_db():
    return get_plugin_db('version_plan')


def _demand_db():
    return get_plugin_db('demand_order')


def _versions():
    try:
        con = _version_db()
        rows = con.execute(
            "SELECT version_no, product_code, vtype, status, freeze_date, test_date, release_date "
            "FROM version_plan_versions WHERE status IN ('测试中','待发布评审') "
            "ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _version_row(no, product):
    """版本必须按「产品 + 版本号」精确命中，不能只拿 version_no 猜。"""
    if not no or not product:
        return None
    try:
        row = _version_db().execute(
            "SELECT * FROM version_plan_versions WHERE version_no=? AND COALESCE(product_code,'')=?",
            (no, product)).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def _can_test(product):
    """测试写权限：管理员，或该产品的负责人；不再允许任意登录用户写结论。"""
    if _is_admin():
        return True
    if not product:
        return False
    me = _me()
    name = _my_name()
    try:
        owners = _version_db().execute(
            "SELECT owner FROM version_plan_products WHERE code=?", (product,)).fetchall()
        for r in owners:
            owner = (r['owner'] or '').strip()
            if owner and owner in (me, name):
                return True
    except Exception:
        pass
    return False


def _deny_batch(bid, msg='你不是该版本的测试责任人，不能修改测试结论'):
    flash(msg, 'error')
    if bid:
        return redirect(url_for('quality_testing.batch_detail', bid=bid))
    return redirect(url_for('quality_testing.index'))


def _orders_of_version(no, product):
    try:
        con = _demand_db()
        rows = con.execute(
            "SELECT * FROM demand_order_orders WHERE version_no=? AND COALESCE(version_product,'')=? "
            "AND status IN ('方案已定','交付中','待验收确认') ORDER BY id",
            (no, product or '')).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                sc = con.execute(
                    "SELECT qa_test_points, dev_plan, test_plan_note FROM demand_order_schemes "
                    "WHERE order_id=? AND is_current=1 ORDER BY id DESC LIMIT 1", (r['id'],)).fetchone()
                if sc:
                    d['test_points'] = sc['qa_test_points'] or ''
                    d['dev_plan'] = sc['dev_plan'] or ''
            except Exception:
                d['test_points'] = ''
            out.append(d)
        return out
    except Exception:
        return []


def _next_batch_no():
    try:
        n = _db().execute('SELECT COUNT(*) c FROM %s WHERE batch_no LIKE ?'
                          % _t(L_BATCHES), ('DT-%s-%%' % _today().replace('-', ''),)).fetchone()['c']
    except Exception:
        n = 0
    return 'DT-%s-%03d' % (_today().replace('-', ''), n + 1)


def _batch_items(batch_id):
    try:
        return [dict(r) for r in _db().execute(
            'SELECT * FROM %s WHERE batch_id=? ORDER BY id' % _t(L_ITEMS), (batch_id,)).fetchall()]
    except Exception:
        return []


def _recount(batch_id):
    db = _db()
    items = _batch_items(batch_id)
    total = len(items)
    passed = sum(1 for x in items if x['result'] == '通过')
    failed = sum(1 for x in items if x['result'] == '不通过')
    blocked = sum(1 for x in items if x['result'] == '阻塞')
    db.execute('UPDATE %s SET total=?, passed=?, failed=?, blocked=? WHERE id=?' % _t(L_BATCHES),
               (total, passed, failed, blocked, batch_id))
    db.commit()
    return total, passed, failed, blocked


RANK = {'待评审': 0, '待方案': 1, '方案已定': 2, '交付中': 3,
        '待验收确认': 4, '验收通过': 5, '已发布': 6, '已关闭': 9}


def _set_demand_status(order_id, status, note):
    try:
        con = _demand_db()
        row = con.execute('SELECT status FROM demand_order_orders WHERE id=?', (order_id,)).fetchone()
        if row and RANK.get(status, 0) <= RANK.get(row['status'], 0):
            return False  # 只前进不后退：已确认/已发布的不因测试批次回退
        con.execute('UPDATE demand_order_orders SET status=?, updated_at=? WHERE id=?',
                    (status, _now(), order_id))
        con.execute('INSERT INTO demand_order_timeline (order_id, action, detail, operator, created_at) '
                    'VALUES (?,?,?,?,?)', (order_id, '部门测试结论', note, _my_name(), _now()))
        con.commit()
        return True
    except Exception:
        return False


@blueprint.route('/quality_testing', strict_slashes=False)
def index():
    _ensure()
    rows = [dict(r) for r in _db().execute(
        'SELECT * FROM %s ORDER BY id DESC LIMIT 80' % _t(L_BATCHES)).fetchall()]
    visible_versions = [v for v in _versions() if _can_test(v['product_code'] or '')]
    visible_batches = [b for b in rows if _can_test(b['product_code'] or '')]
    return render_template('dt_index.html', batches=visible_batches, versions=visible_versions,
                           is_admin=_is_admin(), active='batches')


@blueprint.route('/quality_testing/new', methods=['POST'])
def new_batch():
    _ensure()
    no = (request.form.get('version_no') or '').strip()
    product = (request.form.get('product_code') or '').strip()
    if not no or not product:
        flash('请选择产品和要转测的版本', 'error')
        return redirect(url_for('quality_testing.index'))
    v = _version_row(no, product)
    if not v:
        flash('版本「%s / %s」不存在；不能只拿版本号跨产品建批次' % (product, no), 'error')
        return redirect(url_for('quality_testing.index'))
    if (v.get('status') or '') not in ('测试中', '待发布评审'):
        flash('版本「%s / %s」当前是「%s」，只有「测试中 / 待发布评审」才能建测试批次'
              % (product, no, v.get('status') or '未知'), 'error')
        return redirect(url_for('quality_testing.index'))
    if not _can_test(product):
        flash('你不是产品「%s」的负责人，不能创建该产品的测试批次' % product, 'error')
        return redirect(url_for('quality_testing.index'))
    db = _db()
    exists = db.execute('SELECT id FROM %s WHERE version_no=? AND COALESCE(product_code,"")=? '
                        'AND status=?' % _t(L_BATCHES), (no, product, BATCH_OPEN)).fetchone()
    if exists:
        flash('这个版本已有进行中的测试批次，先去完成它', 'error')
        return redirect(url_for('quality_testing.batch_detail', bid=exists['id']))
    orders = _orders_of_version(no, product)
    if not orders:
        flash('这个版本还没有可测试的需求（需求必须已排进该产品+版本且未关闭）', 'error')
        return redirect(url_for('quality_testing.index'))
    batch_no = _next_batch_no()
    name = (request.form.get('name') or '').strip() or ('%s 转测批次' % no)
    scope = [{
        'order_id': d['id'], 'order_no': d.get('no') or '',
        'title': d.get('title') or '', 'acceptance': d.get('acceptance') or '',
        'test_points': d.get('test_points') or '',
    } for d in orders]
    cur = db.execute('INSERT INTO %s (batch_no, name, version_no, product_code, status, total, scope_json, '
                     'created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)' % _t(L_BATCHES),
                     (batch_no, name, no, product, BATCH_OPEN, len(orders),
                      json.dumps(scope, ensure_ascii=False), _my_name(), _now()))
    batch_id = cur.lastrowid
    for d in orders:
        db.execute('INSERT INTO %s (batch_id, order_id, order_no, title, version_no, acceptance, test_points) '
                   'VALUES (?,?,?,?,?,?,?)' % _t(L_ITEMS),
                   (batch_id, d['id'], d.get('no') or '', d.get('title') or '', no,
                    d.get('acceptance') or '', d.get('test_points') or ''))
    db.commit()
    flash('已创建测试批次 %s，共 %d 条需求' % (batch_no, len(orders)), 'success')
    return redirect(url_for('quality_testing.batch_detail', bid=batch_id))


@blueprint.route('/quality_testing/batch/<int:bid>')
def batch_detail(bid):
    _ensure()
    b = _db().execute('SELECT * FROM %s WHERE id=?' % _t(L_BATCHES), (bid,)).fetchone()
    if not b:
        flash('批次不存在', 'error')
        return redirect(url_for('quality_testing.index'))
    items = _batch_items(bid)
    return render_template('dt_detail.html', b=dict(b), items=items, RESULTS=RESULTS,
                           active='batches', can_test=_can_test(b['product_code'] or ''))


@blueprint.route('/quality_testing/batch/<int:bid>/item/<int:iid>', methods=['POST'])
def item_update(bid, iid):
    _ensure()
    db = _db()
    b = db.execute('SELECT * FROM %s WHERE id=?' % _t(L_BATCHES), (bid,)).fetchone()
    if not b:
        flash('批次不存在', 'error')
        return redirect(url_for('quality_testing.index'))
    if not _can_test(b['product_code'] or ''):
        return _deny_batch(bid)
    if b['status'] != BATCH_OPEN:
        flash('批次当前是「%s」，不能再改结论' % b['status'], 'error')
        return redirect(url_for('quality_testing.batch_detail', bid=bid))
    result = request.form.get('result') or '待测试'
    if result not in RESULTS:
        result = '待测试'
    note = (request.form.get('note') or '').strip()
    db.execute('UPDATE %s SET result=?, note=?, tested_by=?, tested_at=? WHERE id=? AND batch_id=?' % _t(L_ITEMS),
               (result, note, _my_name(), _now(), iid, bid))
    db.commit()
    total, passed, failed, blocked = _recount(bid)
    flash('已记录：%s（通过 %d / 不通过 %d / 阻塞 %d）' % (result, passed, failed, blocked), 'success')
    return redirect(url_for('quality_testing.batch_detail', bid=bid))


@blueprint.route('/quality_testing/batch/<int:bid>/complete', methods=['POST'])
def complete_batch(bid):
    _ensure()
    db = _db()
    b = db.execute('SELECT * FROM %s WHERE id=?' % _t(L_BATCHES), (bid,)).fetchone()
    if not b:
        flash('批次不存在', 'error')
        return redirect(url_for('quality_testing.index'))
    if not _can_test(b['product_code'] or ''):
        return _deny_batch(bid)
    if b['status'] == BATCH_DONE:
        flash('批次已经完成', 'error')
        return redirect(url_for('quality_testing.batch_detail', bid=bid))
    if b['status'] != BATCH_OPEN:
        flash('批次当前是「%s」，不能完成；退回后请重新建批次' % b['status'], 'error')
        return redirect(url_for('quality_testing.batch_detail', bid=bid))
    v = _version_row(b['version_no'], b['product_code'] or '')
    if not v or (v.get('status') or '') not in ('测试中', '待发布评审'):
        flash('版本当前不是测试中/待发布评审，不能完成测试批次', 'error')
        return redirect(url_for('quality_testing.batch_detail', bid=bid))
    items = _batch_items(bid)
    pending = [x for x in items if x['result'] == '待测试']
    if pending:
        flash('还有 %d 条需求没给结论，不能完成批次' % len(pending), 'error')
        return redirect(url_for('quality_testing.batch_detail', bid=bid))
    conclusion = (request.form.get('conclusion') or '').strip()
    if not conclusion:
        flash('请填写测试结论', 'error')
        return redirect(url_for('quality_testing.batch_detail', bid=bid))
    db.execute('UPDATE %s SET status=?, conclusion=?, completed_by=?, completed_at=? WHERE id=?' % _t(L_BATCHES),
               (BATCH_DONE, conclusion, _my_name(), _now(), bid))
    db.commit()
    # 写回需求：通过 → 待验收确认；不通过/阻塞 → 交付中，由 WBS 继续处理
    for x in items:
        target = '待验收确认' if x['result'] == '通过' else '交付中'
        _set_demand_status(x['order_id'], target, '批次 %s：%s%s'
                          % (b['batch_no'], x['result'], ('；' + x['note']) if x['note'] else ''))
    _recount(bid)
    flash('测试批次已完成；通过的 %d 条需求已进入「待验收确认」，请通知需求人做需求闭环确认。测试插件不发布版本，发布评审请到版本规划。'
          % sum(1 for x in items if x['result'] == '通过'), 'success')
    return redirect(url_for('quality_testing.batch_detail', bid=bid))
