# -*- coding: utf-8 -*-
"""部门测试 · 测试管理（原生平台插件）

替换 v17 的演示壳：完整承接「转测任务 → 迭代版本 → 需求池/测试点/用例库 → 执行结果 →
缺陷 → 报告 → 分析」全链路，并继续向 dt_batches/dt_items 投影，保证需求工单与版本规划门禁不受影响。
"""
import io
import json
import os
import re
from datetime import datetime

from flask import (current_app, flash, jsonify, redirect, render_template,
                   request, send_file, url_for)

from plugin_system import get_plugin_db
from plugins.quality_testing import qt_charts as charts
from plugins.quality_testing import qt_db as D
from plugins.quality_testing import qt_excel as X
from plugins.base import make_blueprint

blueprint = make_blueprint('quality_testing', __name__, url_prefix='/quality_testing')

PID = 'quality_testing'


@blueprint.before_request
def _boot():
    D.ensure()


def _ctx(**kw):
    ctx = {
        'qt_role': D.role(),
        'qt_me': D.my_name(),
        'qt_username': D.me(),
        'qt_admin': D.is_admin(),
        'qt_can_edit': D.role() in ('admin', 'user'),
        'today': D.today(),
    }
    ctx.update(kw)
    return ctx


def _campaign_or_404(cid):
    return D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_campaigns'), (cid,))


def _round_or_404(rid):
    r = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_rounds'), (rid,))
    if not r:
        return None
    r['campaign'] = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_campaigns'), (r['campaign_id'],)) or {}
    return r


def _sync_campaign(cid):
    for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)):
        D.sync_round(r['id'])


def _deny(msg='只有任务创建人、任务负责人或测试管理员可以修改'):
    flash(msg, 'error')
    return redirect(request.referrer or url_for('quality_testing.index'))


@blueprint.route('/qt.css')
def qt_css():
    path = os.path.join(os.path.dirname(__file__), 'static', 'qt.css')
    return send_file(path, mimetype='text/css')


def _products():
    """版本规划产品 + 本插件已有任务/批次用过的产品，避免新产品无法选。"""
    out, seen = [], set()
    try:
        con = get_plugin_db('version_plan')
        for r in con.execute('SELECT code, name, owner FROM version_plan_products WHERE status!="停用" ORDER BY id'):
            d = dict(r)
            code = (d.get('code') or '').strip()
            if code and code not in seen:
                seen.add(code)
                out.append(d)
    except Exception:
        pass
    try:
        for r in D.q('SELECT product_code AS code, COUNT(*) c FROM %s WHERE COALESCE(product_code,"")!="" '
                     'GROUP BY product_code ORDER BY c DESC' % D.t('qt_campaigns')):
            code = (r.get('code') or '').strip()
            if code and code not in seen:
                seen.add(code)
                out.append({'code': code, 'name': code, 'owner': ''})
    except Exception:
        pass
    return out


def _upload_root():
    # 放在 data/ 下，随平台“business.db + data 目录”备份一起归档
    base = os.path.dirname(os.path.abspath(current_app.config['DATABASE']))
    root = os.path.join(base, 'data', 'quality_testing_uploads')
    os.makedirs(root, exist_ok=True)
    return root


def _legacy_upload_root():
    base = os.path.dirname(os.path.abspath(current_app.config['DATABASE']))
    return os.path.join(base, 'quality_testing_uploads')


def _safe_url(v):
    v = (v or '').strip()
    return v if re.match(r'^https?://', v, re.I) else ''


def _size(fs):
    if not fs:
        return 0
    pos = fs.tell()
    fs.seek(0, os.SEEK_END)
    n = fs.tell()
    fs.seek(pos)
    return n


# ==================== 概览 ====================
@blueprint.route('/', strict_slashes=False)
def index():
    camps = D.q('SELECT * FROM %s ORDER BY CASE status WHEN "active" THEN 0 ELSE 1 END, id DESC'
                % D.t('qt_campaigns'))
    for c in camps:
        c['stats'] = D.campaign_stats(c['id'])
    rounds = D.campaign_round_rows()
    for r in rounds:
        r['stats'] = D.round_stats(r['id'])
    total_cases = D.scalar('SELECT COUNT(*) FROM %s WHERE deleted_at IS NULL' % D.t('qt_cases'))
    total_reqs = D.scalar('SELECT COUNT(*) FROM %s WHERE deleted_at IS NULL' % D.t('qt_requirements'))
    open_defects = D.scalar('SELECT COUNT(*) FROM %s WHERE status!="已解决"' % D.t('qt_defects'))
    running = [r for r in rounds if r['status'] in ('准备中', '测试中')]
    pending_exec = [r for r in running if (r.get('stats') or {}).get('notrun')]
    pending_cases = sum((r.get('stats') or {}).get('notrun', 0) for r in pending_exec)
    todos = []
    for r in running:
        st = r['stats']
        if st['case_total'] == 0:
            todos.append({'kind': 'scope', 'title': '%s %s 还没有用例进入测试范围' % (r['campaign_name'], r['version_no'] or r['name']),
                          'url': url_for('quality_testing.round_detail', rid=r['id'], tab='scope')})
        elif st['notrun']:
            todos.append({'kind': 'exec', 'title': '%s %s 还有 %d 条用例未执行' % (r['campaign_name'], r['version_no'] or r['name'], st['notrun']),
                          'url': url_for('quality_testing.round_detail', rid=r['id'], tab='exec')})
        elif st['fail'] or st['blocked']:
            todos.append({'kind': 'defect', 'title': '%s %s 有 %d 条失败 / %d 条阻塞待处理' % (r['campaign_name'], r['version_no'] or r['name'], st['fail'], st['blocked']),
                          'url': url_for('quality_testing.round_detail', rid=r['id'], tab='exec')})
    for c in camps:
        if c['status'] == 'active' and not c['stats']['rounds']:
            todos.append({'kind': 'round', 'title': '任务「%s」还没有迭代版本' % c['name'],
                          'url': url_for('quality_testing.campaign_detail', cid=c['id'])})
    defect_rows = D.q('SELECT d.*, c.name AS campaign_name FROM %s d LEFT JOIN %s c ON c.id=d.campaign_id '
                      'WHERE d.status!="已解决" ORDER BY d.id DESC LIMIT 6' % (D.t('qt_defects'), D.t('qt_campaigns')))
    overview = {
        'camps': camps, 'rounds': rounds[:8], 'total_cases': total_cases, 'total_reqs': total_reqs,
        'running': len(running), 'pending_exec': len(pending_exec), 'pending_cases': pending_cases,
        'open_defects': open_defects,
        'todos': todos[:8], 'defects': defect_rows,
    }
    return render_template('qt_overview.html', **_ctx(page='overview', o=overview))


# ==================== 转测任务 ====================
@blueprint.route('/campaigns')
def campaigns():
    status = request.args.get('status') or 'active'
    sql = 'SELECT * FROM %s WHERE 1=1' % D.t('qt_campaigns')
    args = []
    if status in ('active', 'archived'):
        sql += ' AND status=?'
        args.append(status)
    sql += ' ORDER BY id DESC'
    rows = D.q(sql, args)
    for c in rows:
        c['stats'] = D.campaign_stats(c['id'])
    counts = {s: D.scalar('SELECT COUNT(*) FROM %s WHERE status=?' % D.t('qt_campaigns'), (s,))
              for s in ('active', 'archived')}
    counts['all'] = counts['active'] + counts['archived']
    return render_template('qt_campaigns.html', **_ctx(page='campaigns', rows=rows, status=status,
                                                      counts=counts, products=_products()))


@blueprint.route('/campaigns/new', methods=['POST'])
def campaign_new():
    if D.role() not in ('admin', 'user'):
        return _deny('当前账号是访客，不能新建任务')
    name = (request.form.get('name') or '').strip()
    if not name:
        flash('请填写任务名称', 'error')
        return redirect(url_for('quality_testing.campaigns'))
    if _products() and not (request.form.get('product_code') or '').strip():
        flash('请选择产品：批次要按产品 + 版本对上版本规划的发布门禁', 'error')
        return redirect(url_for('quality_testing.campaigns'))
    cid = D.run('INSERT INTO %s(name, product_code, target_version, owner, description, plan_release_date, status, '
                'created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,"active",?,?,?)' % D.t('qt_campaigns'),
                (name, (request.form.get('product_code') or '').strip(),
                 D.normalize_version(request.form.get('target_version') or ''),
                 (request.form.get('owner') or '').strip(), (request.form.get('description') or '').strip(),
                 (request.form.get('plan_release_date') or '').strip(), D.me(), D.now(), D.now()))
    flash('转测任务已创建，下一步：建一个迭代版本并导入需求', 'success')
    return redirect(url_for('quality_testing.campaign_detail', cid=cid))


@blueprint.route('/campaigns/<int:cid>')
def campaign_detail(cid):
    c = _campaign_or_404(cid)
    if not c:
        flash('任务不存在', 'error')
        return redirect(url_for('quality_testing.campaigns'))
    tab = request.args.get('tab') or 'rounds'
    rounds = D.q('SELECT * FROM %s WHERE campaign_id=? ORDER BY iteration_no DESC, id DESC' % D.t('qt_rounds'), (cid,))
    for r in rounds:
        r['stats'] = D.round_stats(r['id'])
    reqs = D.q('SELECT r.*, (SELECT COUNT(*) FROM %s p WHERE p.requirement_id=r.id AND p.deleted_at IS NULL) points, '
               '(SELECT COUNT(*) FROM %s ca WHERE ca.requirement_id=r.id AND ca.deleted_at IS NULL) cases '
               'FROM %s r WHERE r.campaign_id=? AND r.deleted_at IS NULL ORDER BY r.id'
               % (D.t('qt_points'), D.t('qt_cases'), D.t('qt_requirements')), (cid,))
    points = D.q('SELECT p.*, r.code AS req_code, r.title AS req_title FROM %s p LEFT JOIN %s r ON r.id=p.requirement_id '
                 'WHERE p.campaign_id=? AND p.deleted_at IS NULL ORDER BY p.id' % (D.t('qt_points'), D.t('qt_requirements')), (cid,))
    cases = D.q('SELECT cs.*, r.code AS req_code, r.title AS req_title FROM %s cs LEFT JOIN %s r ON r.id=cs.requirement_id '
                'WHERE cs.campaign_id=? AND cs.deleted_at IS NULL ORDER BY cs.id' % (D.t('qt_cases'), D.t('qt_requirements')), (cid,))
    trashed = {
        'requirements': D.q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NOT NULL ORDER BY deleted_at DESC' % D.t('qt_requirements'), (cid,)),
        'points': D.q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NOT NULL ORDER BY deleted_at DESC' % D.t('qt_points'), (cid,)),
        'cases': D.q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NOT NULL ORDER BY deleted_at DESC' % D.t('qt_cases'), (cid,)),
    }
    stats = D.campaign_stats(cid)
    return render_template('qt_campaign.html', **_ctx(page='campaigns', c=c, rounds=rounds, reqs=reqs,
                                                      points=points, cases=cases, stats=stats, tab=tab,
                                                      trashed=trashed, products=_products(),
                                                      can_edit=D.can_edit(c)))


@blueprint.route('/campaigns/<int:cid>/update', methods=['POST'])
def campaign_update(cid):
    c = _campaign_or_404(cid)
    if not c:
        return redirect(url_for('quality_testing.campaigns'))
    if not D.can_edit(c):
        return _deny()
    D.run('UPDATE %s SET name=?, product_code=?, target_version=?, owner=?, description=?, plan_release_date=?, '
          'updated_at=? WHERE id=?' % D.t('qt_campaigns'),
          ((request.form.get('name') or c['name']).strip(),
           (request.form.get('product_code') or '').strip(),
           D.normalize_version(request.form.get('target_version') or ''),
           (request.form.get('owner') or '').strip(),
           (request.form.get('description') or '').strip(),
           (request.form.get('plan_release_date') or '').strip(), D.now(), cid))
    for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)):
        D.sync_round(r['id'])
    flash('任务信息已保存，批次投影已刷新', 'success')
    return redirect(url_for('quality_testing.campaign_detail', cid=cid))


@blueprint.route('/campaigns/<int:cid>/archive', methods=['POST'])
def campaign_archive(cid):
    c = _campaign_or_404(cid)
    if not c:
        return redirect(url_for('quality_testing.campaigns'))
    if not D.is_admin():
        return _deny('只有测试管理员可以归档 / 恢复任务')
    target = 'archived' if c['status'] == 'active' else 'active'
    D.run('UPDATE %s SET status=?, archived_at=?, updated_at=? WHERE id=?' % D.t('qt_campaigns'),
          (target, D.now() if target == 'archived' else None, D.now(), cid))
    flash('任务已%s' % ('归档（只读）' if target == 'archived' else '恢复'), 'success')
    return redirect(url_for('quality_testing.campaign_detail', cid=cid))


@blueprint.route('/campaigns/<int:cid>/demand-link', methods=['POST'])
def campaign_demand_link(cid):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    n = D.link_demand(cid)
    for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)):
        D.sync_round(r['id'])
    flash('按「标题 + 版本 + 产品」自动关联平台需求工单：新增 %d 条' % n, 'success')
    return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='reqs'))


# ==================== 迭代 ====================
@blueprint.route('/campaigns/<int:cid>/rounds/new', methods=['POST'])
def round_new(cid):
    c = _campaign_or_404(cid)
    if not c:
        return redirect(url_for('quality_testing.campaigns'))
    if not D.can_edit(c):
        return _deny()
    name = (request.form.get('name') or '').strip()
    if not name:
        flash('请填写迭代目标', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid))
    n = D.scalar('SELECT COUNT(*) FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)) + 1
    rid = D.run('INSERT INTO %s(campaign_id, name, description, iteration_no, version_no, is_release, start_date, '
                'end_date, status, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,"准备中",?,?,?)'
                % D.t('qt_rounds'),
                (cid, name, (request.form.get('description') or '').strip(), n,
                 D.normalize_version(request.form.get('version_no') or '') or (c.get('target_version') or ''),
                 1 if request.form.get('is_release') else 0,
                 (request.form.get('start_date') or '').strip(), (request.form.get('end_date') or '').strip(),
                 D.me(), D.now(), D.now()))
    D.sync_round(rid)
    flash('迭代已创建，去「转测单」勾选新增设计与基线功能，测试范围会自动生成', 'success')
    return redirect(url_for('quality_testing.round_detail', rid=rid, tab='order'))


@blueprint.route('/rounds/<int:rid>')
def round_detail(rid):
    r = _round_or_404(rid)
    if not r:
        flash('迭代不存在', 'error')
        return redirect(url_for('quality_testing.index'))
    tab = request.args.get('tab') or 'exec'
    c = r['campaign']
    stats = D.round_stats(rid)
    scope_map = D.scope_source_map(rid)
    source_label = {'new_feature': '新增设计', 'baseline': '基线功能', 'defect': '回归缺陷', 'manual': '手工增补'}
    reqs = D.q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NULL ORDER BY id' % D.t('qt_requirements'), (c['id'],))
    req_map = {x['id']: x for x in reqs}
    exec_rows = D.q('SELECT * FROM %s WHERE round_id=?' % D.t('qt_executions'), (rid,))
    execs = {x['case_id']: x for x in exec_rows}
    result_map = {k: (v.get('result') or 'notrun') for k, v in execs.items()}
    scope_reqs = []
    for rid_, src in scope_map.items():
        req = req_map.get(rid_)
        if not req:
            continue
        req = dict(req)
        req['scope_source'] = source_label.get(src, src)
        case_ids = D.effective_case_ids(rid, {rid_})
        req['case_count'] = len(case_ids)
        res = {'pass': 0, 'fail': 0, 'blocked': 0, 'notrun': 0}
        for cid_ in case_ids:
            key = result_map.get(cid_, 'notrun')
            res[key] = res.get(key, 0) + 1
        req['exec'] = res
        req['rate'] = round(res['pass'] * 100.0 / len(case_ids), 0) if case_ids else 0
        scope_reqs.append(req)
    scope_reqs.sort(key=lambda x: (x.get('code') or '', x['id']))
    q = (request.args.get('q') or '').strip()
    result_filter = request.args.get('result') or ''
    req_filter = request.args.get('req') or ''
    case_ids = D.effective_case_ids(rid)
    cases = []
    if case_ids:
        marks = ','.join('?' * len(case_ids))
        rows = D.q('SELECT cs.*, r.code AS req_code, r.title AS req_title FROM %s cs LEFT JOIN %s r ON r.id=cs.requirement_id '
                   'WHERE cs.id IN (%s) ORDER BY cs.requirement_id, cs.id' % (D.t('qt_cases'), D.t('qt_requirements'), marks),
                   tuple(case_ids))
        for row in rows:
            row['exec'] = execs.get(row['id']) or {'id': 0, 'result': 'notrun', 'actual': '', 'bug_no': '',
                                                    'defect_status': '待修复', 'remark': '', 'executor': '',
                                                    'exec_date': ''}
            row['result'] = row['exec']['result'] or 'notrun'
            if q and q.lower() not in ((row['code'] or '') + (row['title'] or '') + (row['req_code'] or '')).lower():
                continue
            if result_filter and row['result'] != result_filter:
                continue
            if req_filter and str(row['requirement_id'] or 0) != req_filter:
                continue
            cases.append(row)
    atts = {}
    for a in D.q('SELECT a.* FROM %s a JOIN %s e ON e.id=a.exec_id WHERE e.round_id=?'
                 % (D.t('qt_exec_attachments'), D.t('qt_executions')), (rid,)):
        atts.setdefault(a['exec_id'], []).append(a)
    for row in cases:
        row['attachments'] = atts.get(row['exec'].get('id') or 0, [])
    order = D.transfer_of(rid)
    order['new_ids'] = [int(x) for x in D.jloads(order.get('new_feature_req_ids'), []) if str(x).isdigit()]
    order['base_ids'] = [int(x) for x in D.jloads(order.get('basic_feature_req_ids'), []) if str(x).isdigit()]
    order['defect_nos'] = [str(x) for x in D.jloads(order.get('regression_defect_nos'), [])]
    reports = D.q('SELECT * FROM %s WHERE round_id=? ORDER BY id DESC' % D.t('qt_reports'), (rid,))
    defects = D.q('SELECT * FROM %s WHERE round_id=? ORDER BY id DESC' % D.t('qt_defects'), (rid,))
    all_defects = D.q('SELECT * FROM %s WHERE campaign_id=? ORDER BY id DESC' % D.t('qt_defects'), (c['id'],))
    return render_template('qt_round.html', **_ctx(page='campaigns', r=r, c=c, stats=stats, tab=tab,
                                                   scope_reqs=scope_reqs, reqs=reqs, cases=cases,
                                                   order=order, reports=reports, defects=defects,
                                                   all_defects=all_defects,
                                                   q=q, result_filter=result_filter, req_filter=req_filter,
                                                   can_edit=D.can_edit(c) and r['status'] not in ('已完成', '已归档'),
                                                   can_reopen=D.can_edit(c) and r['status'] == '已完成'))


@blueprint.route('/rounds/<int:rid>/update', methods=['POST'])
def round_update(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('quality_testing.index'))
    if not D.can_edit(r['campaign']) or r['status'] == '已归档':
        return _deny()
    D.run('UPDATE %s SET name=?, description=?, version_no=?, is_release=?, start_date=?, end_date=?, updated_at=? WHERE id=?'
          % D.t('qt_rounds'),
          ((request.form.get('name') or r['name']).strip(), (request.form.get('description') or '').strip(),
           D.normalize_version(request.form.get('version_no') or ''), 1 if request.form.get('is_release') else 0,
           (request.form.get('start_date') or '').strip(), (request.form.get('end_date') or '').strip(), D.now(), rid))
    D.sync_round(rid)
    flash('迭代信息已保存', 'success')
    return redirect(url_for('quality_testing.round_detail', rid=rid, tab='order'))


@blueprint.route('/rounds/<int:rid>/status', methods=['POST'])
def round_status(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('quality_testing.index'))
    if not D.can_edit(r['campaign']):
        return _deny()
    target = (request.form.get('status') or '').strip()
    if target not in D.ROUND_STATUS:
        flash('状态不合法', 'error')
        return redirect(url_for('quality_testing.round_detail', rid=rid))
    if target == '已完成':
        ok, reason = D.complete_round(rid, (request.form.get('conclusion') or '').strip())
        if not ok:
            flash(reason or '暂不满足完成条件', 'error')
            return redirect(url_for('quality_testing.round_detail', rid=rid, tab='exec'))
        flash('迭代已完成；通过的用例对应需求已写回「待验收确认」，批次同步为测试完成，可去版本规划提交发布评审', 'success')
        return redirect(url_for('quality_testing.round_detail', rid=rid, tab='analysis'))
    if target in ('准备中', '测试中'):
        D.run('UPDATE %s SET status=?, conclusion="", completed_by="", completed_at=NULL, case_snapshot="", updated_at=? WHERE id=?'
              % D.t('qt_rounds'), (target, D.now(), rid))
    else:
        D.run('UPDATE %s SET status=?, updated_at=? WHERE id=?' % D.t('qt_rounds'), (target, D.now(), rid))
    D.sync_round(rid)
    flash('迭代状态已改为「%s」' % target, 'success')
    return redirect(url_for('quality_testing.round_detail', rid=rid))


# ==================== 转测单 ====================
@blueprint.route('/rounds/<int:rid>/order', methods=['POST'])
def order_save(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('quality_testing.index'))
    if not D.can_edit(r['campaign']) or r['status'] in ('已完成', '已归档'):
        return _deny('迭代已完成或已归档，先改回「测试中」再调整转测单')
    f = request.form
    req_ids = {x['id']: x for x in D.q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NULL'
                                       % D.t('qt_requirements'), (r['campaign_id'],))}
    new_ids = [int(x) for x in f.getlist('new_feature_req_ids') if x.isdigit() and int(x) in req_ids]
    base_ids = [int(x) for x in f.getlist('basic_feature_req_ids') if x.isdigit() and int(x) in req_ids]
    defect_nos = [x for x in f.getlist('regression_defects') if x]
    if defect_nos:
        marks = ','.join('?' * len(defect_nos))
        defect_rows = D.q('SELECT * FROM %s WHERE campaign_id=? AND description IN (%s)'
                          % (D.t('qt_defects'), marks), (r['campaign_id'],) + tuple(defect_nos))
    else:
        defect_rows = []

    def merge(manual, ids):
        lines = [manual.strip()] if (manual or '').strip() else []
        for i in ids:
            req = req_ids[i]
            lines.append('%s %s' % (req.get('code') or '', req.get('title') or ''))
        return '\n'.join([x for x in lines if x])

    existing = D.transfer_of(rid)
    regression_text = '\n'.join([x for x in [(f.get('regression_defects_text') or '').strip()]
                                 + [d['description'] for d in defect_rows] if x])
    values = (rid, (f.get('software_version') or '').strip(), (f.get('hw_sn') or '').strip(),
              (f.get('download_url') or '').strip(), (f.get('product_manager') or '').strip(),
              (f.get('test_manager') or '').strip(), merge(f.get('new_features') or '', new_ids),
              json.dumps(new_ids), regression_text, json.dumps(defect_nos),
              merge(f.get('basic_features') or '', base_ids), json.dumps(base_ids),
              (f.get('focus_points') or '').strip(), D.my_name(), D.now())
    if existing:
        D.run('UPDATE %s SET software_version=?, hw_sn=?, download_url=?, product_manager=?, test_manager=?, '
              'new_features=?, new_feature_req_ids=?, regression_defects=?, regression_defect_nos=?, '
              'basic_features=?, basic_feature_req_ids=?, focus_points=?, updated_by=?, updated_at=? WHERE round_id=?'
              % D.t('qt_transfers'),
              values[1:] + (rid,))
    else:
        D.run('INSERT INTO %s(round_id, software_version, hw_sn, download_url, product_manager, test_manager, '
              'new_features, new_feature_req_ids, regression_defects, regression_defect_nos, basic_features, '
              'basic_feature_req_ids, focus_points, updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)'
              % D.t('qt_transfers'), values)
    D.sync_round(rid)
    flash('转测单已保存，测试范围按「新增设计 + 基线功能 + 回归缺陷」自动刷新', 'success')
    return redirect(url_for('quality_testing.round_detail', rid=rid, tab='order'))


@blueprint.route('/rounds/<int:rid>/order/export')
def order_export(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('quality_testing.index'))
    o = D.transfer_of(rid)
    fields = [('软件版本', o.get('software_version') or r['version_no']), ('硬件型号', o.get('hw_sn')),
              ('获取链接', o.get('download_url')), ('产品经理', o.get('product_manager')),
              ('测试经理', o.get('test_manager')), ('新增设计', o.get('new_features')),
              ('回归缺陷', o.get('regression_defects')), ('基线功能', o.get('basic_features')),
              ('重点关注', o.get('focus_points'))]
    data = X.build_sheet(['字段', '内容'], fields, '转测单')
    name = '转测单_%s_%s.xlsx' % (r['campaign'].get('product_code') or 'QT', (r['version_no'] or 'round%s' % rid).replace('/', '-'))
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ==================== 执行 ====================
@blueprint.route('/rounds/<int:rid>/exec', methods=['POST'])
def exec_save(rid):
    r = _round_or_404(rid)
    if not r:
        return jsonify({'ok': False, 'msg': '迭代不存在'}), 404
    if not D.can_edit(r['campaign']) or r['status'] in ('已完成', '已归档'):
        return jsonify({'ok': False, 'msg': '只读：无权修改，或迭代已完成/已归档（先改回测试中）'}), 403
    f = request.form
    case_id = int(f.get('case_id') or 0)
    case = D.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % D.t('qt_cases'), (case_id,))
    if not case or case_id not in D.effective_case_ids(rid):
        return jsonify({'ok': False, 'msg': '用例不在本迭代测试范围内'}), 400
    result = (f.get('result') or 'notrun').strip()
    if result not in D.RESULTS:
        result = 'notrun'
    actual = (f.get('actual') or '').strip()
    bug_no = (f.get('bug_no') or '').strip()
    dstatus = (f.get('defect_status') or '待修复').strip()
    if dstatus not in D.DEFECT_STATUS:
        dstatus = '待修复'
    remark = (f.get('remark') or '').strip()
    executor = (f.get('executor') or D.my_name()).strip()
    edate = (f.get('exec_date') or D.today()).strip()
    old = D.one('SELECT * FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_executions'), (rid, case_id))
    if old:
        if result == 'pass':
            bug_no, dstatus = '', '待修复'
        D.run('UPDATE %s SET result=?, actual=?, executor=?, exec_date=?, bug_no=?, defect_status=?, remark=?, updated_at=? WHERE id=?'
              % D.t('qt_executions'), (result, actual, executor, edate, bug_no, dstatus, remark, D.now(), old['id']))
        exec_id = old['id']
    else:
        exec_id = D.run('INSERT INTO %s(round_id, case_id, result, actual, executor, exec_date, bug_no, defect_status, remark, updated_at) '
                        'VALUES (?,?,?,?,?,?,?,?,?,?)' % D.t('qt_executions'),
                        (rid, case_id, result, actual, executor, edate, bug_no, dstatus, remark, D.now()))
    _sync_defect(exec_id, r, case, result, bug_no, dstatus)
    D.recompute_round_status(rid)
    D.sync_round(rid)
    st = D.round_stats(rid)
    return jsonify({'ok': True, 'result': result, 'result_label': D.RESULT_LABEL[result],
                    'stats': st, 'exec_id': exec_id})


def _sync_defect(exec_id, r, case, result, bug_no, dstatus):
    auto = D.one('SELECT * FROM %s WHERE exec_id=?' % D.t('qt_defects'), (exec_id,))
    want = result in ('fail', 'blocked') and bool(bug_no)
    if not want:
        if auto and auto.get('created_by') == '自动':
            D.run('UPDATE %s SET status="已解决", updated_at=? WHERE id=?' % D.t('qt_defects'), (D.now(), auto['id']))
        D.run('DELETE FROM %s WHERE exec_id=?' % D.t('qt_defect_mutes'), (exec_id,))
        return
    url = bug_no if re.match(r'^https?://', bug_no) else ''
    if not auto and D.one('SELECT 1 FROM %s WHERE exec_id=?' % D.t('qt_defect_mutes'), (exec_id,)):
        return
    if auto:
        D.run('UPDATE %s SET description=?, zentao_url=?, status=?, case_id=?, requirement_id=?, updated_at=? WHERE id=?'
              % D.t('qt_defects'),
              (bug_no, url, dstatus, case['id'], case['requirement_id'] or 0, D.now(), auto['id']))
    else:
        D.run('INSERT INTO %s(campaign_id, round_id, requirement_id, case_id, point_id, description, zentao_url, status, '
              'exec_id, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,"自动",?,?)' % D.t('qt_defects'),
              (r['campaign_id'], r['id'], case['requirement_id'] or 0, case['id'], case['point_id'] or 0,
               bug_no, url, dstatus, exec_id, D.now(), D.now()))


@blueprint.route('/rounds/<int:rid>/exec/bulk', methods=['POST'])
def exec_bulk(rid):
    r = _round_or_404(rid)
    if not r or not D.can_edit(r['campaign']) or r['status'] in ('已完成', '已归档'):
        return _deny('迭代已完成或已归档，先改回「测试中」再批量执行')
    result = (request.form.get('result') or 'pass').strip()
    if result not in D.RESULTS:
        flash('结果不合法', 'error')
        return redirect(url_for('quality_testing.round_detail', rid=rid, tab='exec'))
    n = 0
    for cid in D.effective_case_ids(rid):
        old = D.one('SELECT id FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_executions'), (rid, cid))
        if old:
            if result == 'pass':
                D.run('UPDATE %s SET result=?, bug_no="", executor=?, exec_date=?, updated_at=? WHERE id=?'
                      % D.t('qt_executions'), (result, D.my_name(), D.today(), D.now(), old['id']))
            else:
                D.run('UPDATE %s SET result=?, executor=?, exec_date=?, updated_at=? WHERE id=?'
                      % D.t('qt_executions'), (result, D.my_name(), D.today(), D.now(), old['id']))
        else:
            D.run('INSERT INTO %s(round_id, case_id, result, executor, exec_date, defect_status, updated_at) '
                  'VALUES (?,?,?,?,?,"待修复",?)' % D.t('qt_executions'),
                  (rid, cid, result, D.my_name(), D.today(), D.now()))
        n += 1
    if result == 'pass':
        D.run('UPDATE %s SET status="已解决", updated_at=? WHERE round_id=? AND created_by="自动"'
              % D.t('qt_defects'), (D.now(), rid))
        D.run('DELETE FROM %s WHERE exec_id IN (SELECT id FROM %s WHERE round_id=?)'
              % (D.t('qt_defect_mutes'), D.t('qt_executions')), (rid,))
    D.recompute_round_status(rid)
    D.sync_round(rid)
    flash('已把 %d 条范围内用例批量标记为「%s」' % (n, D.RESULT_LABEL[result]), 'success')
    return redirect(url_for('quality_testing.round_detail', rid=rid, tab='exec'))


@blueprint.route('/rounds/<int:rid>/cases/<int:case_id>/toggle', methods=['POST'])
def case_toggle(rid, case_id):
    r = _round_or_404(rid)
    if not r or not D.can_edit(r['campaign']) or r['status'] in ('已完成', '已归档'):
        return _deny('迭代已完成或已归档，先改回「测试中」再调整用例范围')
    mode = (request.form.get('mode') or 'exclude').strip()
    case = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL'
                 % D.t('qt_cases'), (case_id, r['campaign_id']))
    if not case:
        return _deny('用例不在本任务内')
    if mode == 'include':
        D.run('DELETE FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_iter_exclusions'), (rid, case_id))
        D.run('INSERT OR IGNORE INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
              % D.t('qt_iter_cases'), (rid, case_id, D.now()))
    else:
        D.run('INSERT OR IGNORE INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
              % D.t('qt_iter_exclusions'), (rid, case_id, D.now()))
    D.sync_round(rid)
    return redirect(url_for('quality_testing.round_detail', rid=rid, tab='scope'))


@blueprint.route('/rounds/<int:rid>/reqs/<int:req_id>/toggle', methods=['POST'])
def req_toggle(rid, req_id):
    r = _round_or_404(rid)
    if not r or not D.can_edit(r['campaign']) or r['status'] in ('已完成', '已归档'):
        return _deny('迭代已完成或已归档，先改回「测试中」再调整需求范围')
    req = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL'
                % D.t('qt_requirements'), (req_id, r['campaign_id']))
    if not req:
        return _deny('需求不在本任务内')
    exists = D.one('SELECT id FROM %s WHERE round_id=? AND requirement_id=?' % D.t('qt_iter_reqs'), (rid, req_id))
    if exists:
        D.run('DELETE FROM %s WHERE id=?' % D.t('qt_iter_reqs'), (exists['id'],))
    else:
        D.run('INSERT OR IGNORE INTO %s(round_id, requirement_id, covered, updated_at) VALUES (?,?,1,?)'
              % D.t('qt_iter_reqs'), (rid, req_id, D.now()))
    D.sync_round(rid)
    return redirect(url_for('quality_testing.round_detail', rid=rid, tab='scope'))


@blueprint.route('/rounds/<int:rid>/attachments', methods=['POST'])
def attachment_upload(rid):
    r = _round_or_404(rid)
    if not r or not D.can_edit(r['campaign']) or r['status'] in ('已完成', '已归档'):
        return _deny('迭代已完成或已归档，先改回「测试中」再上传附件')
    case_id = int(request.form.get('case_id') or 0)
    fs = request.files.get('file')
    if not fs or not fs.filename:
        flash('请选择文件', 'error')
        return redirect(url_for('quality_testing.round_detail', rid=rid, tab='exec'))
    e = D.one('SELECT * FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_executions'), (rid, case_id))
    if not e:
        flash('请先保存这条用例的执行结果，再上传证明', 'error')
        return redirect(url_for('quality_testing.round_detail', rid=rid, tab='exec'))
    if _size(fs) > 30 * 1024 * 1024:
        flash('单个附件不能超过 30MB', 'error')
        return redirect(url_for('quality_testing.round_detail', rid=rid, tab='exec'))
    folder = os.path.join(_upload_root(), str(rid), str(e['id']))
    os.makedirs(folder, exist_ok=True)
    ext = os.path.splitext(fs.filename)[1][:12]
    seq = D.scalar('SELECT COUNT(*) FROM %s WHERE exec_id=?' % D.t('qt_exec_attachments'), (e['id'],)) + 1
    stored = '%s_%s%s' % (datetime.now().strftime('%Y%m%d%H%M%S'), seq, ext)
    fs.save(os.path.join(folder, stored))
    D.run('INSERT INTO %s(exec_id, file_name, original_name, stored_name, size, created_at) VALUES (?,?,?,?,?,?)'
          % D.t('qt_exec_attachments'),
          (e['id'], fs.filename, fs.filename, stored, os.path.getsize(os.path.join(folder, stored)), D.now()))
    flash('附件已上传', 'success')
    return redirect(url_for('quality_testing.round_detail', rid=rid, tab='exec'))


@blueprint.route('/attachments/<int:aid>')
def attachment_download(aid):
    a = D.one('SELECT a.*, e.round_id FROM %s a JOIN %s e ON e.id=a.exec_id WHERE a.id=?'
              % (D.t('qt_exec_attachments'), D.t('qt_executions')), (aid,))
    if not a:
        flash('附件不存在', 'error')
        return redirect(url_for('quality_testing.index'))
    path = os.path.join(_upload_root(), str(a['round_id']), str(a['exec_id']), a['stored_name'])
    if not os.path.exists(path):
        legacy = os.path.join(_legacy_upload_root(), str(a['round_id']), str(a['exec_id']), a['stored_name'])
        if os.path.exists(legacy):
            path = legacy
    if not os.path.exists(path):
        flash('附件文件已丢失', 'error')
        return redirect(url_for('quality_testing.round_detail', rid=a['round_id'], tab='exec'))
    return send_file(path, as_attachment=True, download_name=a['original_name'] or a['stored_name'])


# ==================== 报告 ====================
@blueprint.route('/rounds/<int:rid>/reports', methods=['POST'])
def report_add(rid):
    r = _round_or_404(rid)
    if not r or not D.can_edit(r['campaign']):
        return _deny()
    url = (request.form.get('url') or '').strip()
    title = (request.form.get('title') or '').strip() or '第 %d 份测试报告' % (
        D.scalar('SELECT COUNT(*) FROM %s WHERE round_id=?' % D.t('qt_reports'), (rid,)) + 1)
    if not url:
        flash('请填写报告链接', 'error')
        return redirect(url_for('quality_testing.round_detail', rid=rid, tab='reports'))
    if not re.match(r'^https?://', url):
        flash('报告链接必须以 http:// 或 https:// 开头', 'error')
        return redirect(url_for('quality_testing.round_detail', rid=rid, tab='reports'))
    D.run('INSERT INTO %s(round_id, title, url, uploaded_by, uploaded_at) VALUES (?,?,?,?,?)' % D.t('qt_reports'),
          (rid, title, url, D.my_name(), D.now()))
    D.run('UPDATE %s SET report_url=? WHERE id=?' % D.t('qt_rounds'), (url, rid))
    D.sync_round(rid)
    flash('报告链接已登记', 'success')
    return redirect(url_for('quality_testing.round_detail', rid=rid, tab='reports'))


@blueprint.route('/rounds/<int:rid>/reports/<int:report_id>/delete', methods=['POST'])
def report_delete(rid, report_id):
    r = _round_or_404(rid)
    if not r or not D.can_edit(r['campaign']):
        return _deny()
    D.run('DELETE FROM %s WHERE id=? AND round_id=?' % D.t('qt_reports'), (report_id, rid))
    flash('报告已删除', 'success')
    return redirect(url_for('quality_testing.round_detail', rid=rid, tab='reports'))


@blueprint.route('/rounds/<int:rid>/report-parse', methods=['POST'])
def report_parse(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('quality_testing.index'))
    if not D.can_edit(r['campaign']):
        return _deny()
    fs = request.files.get('file')
    if not fs or not fs.filename:
        flash('请选择测试报告文件（junit xml / pytest json / robot xml / docx / xlsx）', 'error')
        return redirect(url_for('quality_testing.round_detail', rid=rid, tab='reports'))
    data = fs.read()
    if len(data) > 30 * 1024 * 1024:
        flash('报告文件不能超过 30MB', 'error')
        return redirect(url_for('quality_testing.round_detail', rid=rid, tab='reports'))
    fmt, rows = X.parse_report(fs.filename, data)
    case_ids = D.effective_case_ids(rid)
    cases = []
    if case_ids:
        marks = ','.join('?' * len(case_ids))
        cases = D.q('SELECT id, code, ref_code, title FROM %s WHERE id IN (%s) AND deleted_at IS NULL'
                    % (D.t('qt_cases'), marks), tuple(case_ids))
    matched = X.match_cases(rows, cases)
    summary = {'format': fmt, 'total': len(matched),
               'matched': sum(1 for x in matched if x['match_id'] and int(x.get('match_score') or 0) >= 60),
               'low': sum(1 for x in matched if x['match_id'] and int(x.get('match_score') or 0) < 60),
               'pass': sum(1 for x in matched if x['result'] == 'pass'),
               'fail': sum(1 for x in matched if x['result'] == 'fail'),
               'blocked': sum(1 for x in matched if x['result'] == 'blocked')}
    payload = json.dumps([{'case_id': x['match_id'], 'title': x['title'], 'result': x['result'],
                           'raw': x.get('raw_result') or '', 'note': (x.get('note') or '')[:300],
                           'score': x['match_score'], 'mode': x['match_mode']} for x in matched],
                         ensure_ascii=False)
    return render_template('qt_report_preview.html', **_ctx(page='campaigns', r=r, c=r['campaign'],
                                                           filename=fs.filename, summary=summary,
                                                           rows=matched[:300], payload=payload,
                                                           truncated=max(len(matched) - 300, 0)))


@blueprint.route('/rounds/<int:rid>/report-apply', methods=['POST'])
def report_apply(rid):
    r = _round_or_404(rid)
    if not r or not D.can_edit(r['campaign']):
        return _deny()
    if r['status'] in ('已完成', '已归档'):
        return _deny('迭代已完成或已归档，先改回「测试中」再回填报告结果')
    try:
        rows = json.loads(request.form.get('payload') or '[]')
    except Exception:
        rows = []
    mode = (request.form.get('mode') or 'overwrite').strip()
    n = skipped = 0
    scope = D.effective_case_ids(rid)
    for x in rows:
        if not isinstance(x, dict):
            skipped += 1
            continue
        cid = x.get('case_id')
        result = x.get('result')
        if not cid or cid not in scope or int(x.get('score') or 0) < 60 or result not in ('pass', 'fail', 'blocked'):
            skipped += 1
            continue
        old = D.one('SELECT * FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_executions'), (rid, cid))
        if old and mode == 'skip' and (old.get('result') or 'notrun') != 'notrun':
            skipped += 1
            continue
        note = ('报告匹配：%s（%s）' % (x.get('mode') or '', x.get('raw') or ''))[:500]
        if old:
            if result == 'pass':
                D.run('UPDATE %s SET result=?, actual=?, executor=?, exec_date=?, bug_no="", updated_at=? WHERE id=?'
                      % D.t('qt_executions'), (result, note, D.my_name(), D.today(), D.now(), old['id']))
            else:
                D.run('UPDATE %s SET result=?, actual=?, executor=?, exec_date=?, updated_at=? WHERE id=?'
                      % D.t('qt_executions'), (result, note, D.my_name(), D.today(), D.now(), old['id']))
        else:
            D.run('INSERT INTO %s(round_id, case_id, result, actual, executor, exec_date, defect_status, updated_at) '
                  'VALUES (?,?,?,?,?,?,"待修复",?)' % D.t('qt_executions'),
                  (rid, cid, result, note, D.my_name(), D.today(), D.now()))
        n += 1
    D.recompute_round_status(rid)
    D.sync_round(rid)
    flash('报告回填完成：写入 %d 条，跳过 %d 条（未匹配或已有结果）' % (n, skipped), 'success')
    return redirect(url_for('quality_testing.round_detail', rid=rid, tab='exec'))


# ==================== 需求 / 测试点 / 用例 ====================
@blueprint.route('/campaigns/<int:cid>/requirements/new', methods=['POST'])
def requirement_new(cid):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    title = (request.form.get('title') or '').strip()
    if not title:
        flash('需求标题必填', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='reqs'))
    demand_no = (request.form.get('demand_no') or '').strip()
    rid_new = D.run('INSERT INTO %s(campaign_id, code, title, description, priority, req_type, source, system_type, module, '
                    'developer, tester, acceptance, demand_no, created_at, updated_at) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_requirements'),
                    (cid, (request.form.get('code') or '').strip() or D.next_code('requirement'), title,
                     (request.form.get('description') or '').strip(), (request.form.get('priority') or '中').strip(),
                     (request.form.get('req_type') or '').strip(), (request.form.get('source') or '').strip(),
                     (request.form.get('system_type') or '').strip(), (request.form.get('module') or '').strip(),
                     (request.form.get('developer') or '').strip(), (request.form.get('tester') or '').strip(),
                     (request.form.get('acceptance') or '').strip(), demand_no, D.now(), D.now()))
    if demand_no:
        con = D._demand_db()
        hit = None
        if con is not None:
            try:
                hit = con.execute('SELECT id, no FROM demand_order_orders WHERE no=?', (demand_no,)).fetchone()
            except Exception:
                hit = None
        if hit:
            D.run('UPDATE %s SET demand_id=? WHERE id=?' % D.t('qt_requirements'), (hit['id'], rid_new))
        else:
            flash('需求工单号 %s 未在需求库中找到，已保存编号但不会写回工单' % demand_no, 'warning')
    flash('需求已新增', 'success')
    return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='reqs'))


@blueprint.route('/campaigns/<int:cid>/requirements/<int:req_id>/update', methods=['POST'])
def requirement_update(cid, req_id):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    f = request.form
    if not (f.get('title') or '').strip():
        flash('需求标题不能为空', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='reqs'))
    D.run('UPDATE %s SET title=?, description=?, priority=?, req_type=?, source=?, system_type=?, module=?, '
          'developer=?, tester=?, acceptance=?, demand_no=?, updated_at=? WHERE id=? AND campaign_id=?'
          % D.t('qt_requirements'),
          ((f.get('title') or '').strip(), (f.get('description') or '').strip(), (f.get('priority') or '中').strip(),
           (f.get('req_type') or '').strip(), (f.get('source') or '').strip(), (f.get('system_type') or '').strip(),
           (f.get('module') or '').strip(), (f.get('developer') or '').strip(), (f.get('tester') or '').strip(),
           (f.get('acceptance') or '').strip(), (f.get('demand_no') or '').strip(), D.now(), req_id, cid))
    if f.get('demand_no'):
        con = D._demand_db()
        hit = None
        if con is not None:
            try:
                hit = con.execute('SELECT id, no FROM demand_order_orders WHERE no=?', (f.get('demand_no').strip(),)).fetchone()
            except Exception:
                hit = None
        if hit:
            D.run('UPDATE %s SET demand_id=?, demand_no=? WHERE id=?' % D.t('qt_requirements'), (hit['id'], hit['no'], req_id))
        else:
            flash('需求工单号 %s 未在需求库中找到，已保存编号但不会写回工单' % f.get('demand_no').strip(), 'warning')
    else:
        D.run('UPDATE %s SET demand_id=0 WHERE id=?' % D.t('qt_requirements'), (req_id,))
    for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)):
        D.sync_round(r['id'])
    flash('需求已更新', 'success')
    return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='reqs'))


@blueprint.route('/campaigns/<int:cid>/<kind>/<int:item_id>/delete', methods=['POST'])
def item_delete(cid, kind, item_id):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    table = {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}.get(kind)
    if not table:
        flash('对象类型不合法', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid))
    D.run('UPDATE %s SET deleted_at=?, deleted_by=? WHERE id=? AND campaign_id=?' % D.t(table),
          (D.now(), D.me(), item_id, cid))
    if kind == 'requirement':
        D.run('UPDATE %s SET deleted_at=?, deleted_by=? WHERE requirement_id=? AND campaign_id=? AND deleted_at IS NULL'
              % D.t('qt_points'), (D.now(), D.me(), item_id, cid))
        D.run('UPDATE %s SET deleted_at=?, deleted_by=? WHERE requirement_id=? AND campaign_id=? AND deleted_at IS NULL'
              % D.t('qt_cases'), (D.now(), D.me(), item_id, cid))
    for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)):
        D.sync_round(r['id'])
    flash('已移入回收站，可在「回收站」恢复' + ('（关联测试点/用例已一并移入）' if kind == 'requirement' else ''), 'success')
    return redirect(url_for('quality_testing.campaign_detail', cid=cid,
                            tab={'requirement': 'reqs', 'point': 'points', 'case': 'cases'}[kind]))


@blueprint.route('/campaigns/<int:cid>/<kind>/<int:item_id>/restore', methods=['POST'])
def item_restore(cid, kind, item_id):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    table = {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}.get(kind)
    if not table:
        return redirect(url_for('quality_testing.campaign_detail', cid=cid))
    D.run('UPDATE %s SET deleted_at=NULL, deleted_by="" WHERE id=? AND campaign_id=?' % D.t(table), (item_id, cid))
    for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)):
        D.sync_round(r['id'])
    flash('已恢复；如果它原来关联了测试点或用例，需要到回收站逐个恢复', 'success')
    return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='trash'))


@blueprint.route('/campaigns/<int:cid>/points/new', methods=['POST'])
def point_new(cid):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    title = (request.form.get('title') or '').strip()
    if not title:
        flash('测试点描述必填', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='points'))
    req_id = int(request.form.get('requirement_id') or 0)
    if req_id and not D.one('SELECT 1 FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL' % D.t('qt_requirements'), (req_id, cid)):
        flash('关联需求不属于本任务', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='points'))
    D.run('INSERT INTO %s(campaign_id, code, requirement_id, title, design_method, expected, created_at, updated_at) '
          'VALUES (?,?,?,?,?,?,?,?)' % D.t('qt_points'),
          (cid, (request.form.get('code') or '').strip() or D.next_code('point'),
           req_id, title,
           (request.form.get('design_method') or '').strip(), (request.form.get('expected') or '').strip(),
           D.now(), D.now()))
    _sync_campaign(cid)
    flash('测试点已新增', 'success')
    return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='points'))


@blueprint.route('/campaigns/<int:cid>/cases/new', methods=['POST'])
def case_new(cid):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    title = (request.form.get('title') or '').strip()
    if not title:
        flash('用例标题必填', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='cases'))
    req_id = int(request.form.get('requirement_id') or 0)
    point_id = int(request.form.get('point_id') or 0)
    if req_id and not D.one('SELECT 1 FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL' % D.t('qt_requirements'), (req_id, cid)):
        flash('关联需求不属于本任务', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='cases'))
    point = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL' % D.t('qt_points'), (point_id, cid)) if point_id else None
    if point_id and not point:
        flash('关联测试点不属于本任务', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='cases'))
    if point and req_id and point.get('requirement_id') and int(point['requirement_id']) != req_id:
        flash('测试点不属于所选需求，请让两者保持一致', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='cases'))
    D.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, case_type, test_env, '
          'precondition, steps, expected, review_status, created_at, updated_at) '
          'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,"draft",?,?)' % D.t('qt_cases'),
          (cid, (request.form.get('code') or '').strip() or D.next_code('case'),
           (request.form.get('ref_code') or '').strip(), title, req_id,
           point_id, (request.form.get('priority') or '中').strip(),
           (request.form.get('case_type') or '').strip(), (request.form.get('test_env') or '').strip(),
           (request.form.get('precondition') or '').strip(), (request.form.get('steps') or '').strip(),
           (request.form.get('expected') or '').strip(), D.now(), D.now()))
    _sync_campaign(cid)
    flash('用例已新增', 'success')
    return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='cases'))


@blueprint.route('/campaigns/<int:cid>/cases/<int:case_id>/update', methods=['POST'])
def case_update(cid, case_id):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    f = request.form
    if not (f.get('title') or '').strip():
        flash('用例标题不能为空', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='cases'))
    req_id = int(f.get('requirement_id') or 0)
    point_id = int(f.get('point_id') or 0)
    if req_id and not D.one('SELECT 1 FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL' % D.t('qt_requirements'), (req_id, cid)):
        return _deny('关联需求不属于本任务')
    point = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL' % D.t('qt_points'), (point_id, cid)) if point_id else None
    if point_id and not point:
        return _deny('关联测试点不属于本任务')
    if point and req_id and point.get('requirement_id') and int(point['requirement_id']) != req_id:
        return _deny('测试点不属于所选需求，请让两者保持一致')
    D.run('UPDATE %s SET title=?, ref_code=?, requirement_id=?, point_id=?, priority=?, case_type=?, test_env=?, '
          'precondition=?, steps=?, expected=?, updated_at=? WHERE id=? AND campaign_id=?' % D.t('qt_cases'),
          ((f.get('title') or '').strip(), (f.get('ref_code') or '').strip(), req_id,
           point_id, (f.get('priority') or '中').strip(), (f.get('case_type') or '').strip(),
           (f.get('test_env') or '').strip(), (f.get('precondition') or '').strip(), (f.get('steps') or '').strip(),
           (f.get('expected') or '').strip(), D.now(), case_id, cid))
    _sync_campaign(cid)
    flash('用例已更新', 'success')
    return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='cases'))


@blueprint.route('/campaigns/<int:cid>/cases/<int:case_id>/review', methods=['POST'])
def case_review(cid, case_id):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    action = (request.form.get('action') or '').strip()
    remark = (request.form.get('remark') or '').strip()
    status = {'submit': 'reviewing', 'approve': 'approved', 'reject': 'rejected'}.get(action)
    if not status:
        flash('评审动作不合法', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='cases'))
    D.run('UPDATE %s SET review_status=?, final_reviewed_at=? WHERE id=? AND campaign_id=?' % D.t('qt_cases'),
          (status, None if status == 'reviewing' else D.now(), case_id, cid))
    D.run('INSERT INTO %s(case_id, action, operator, remark, created_at) VALUES (?,?,?,?,?)'
          % D.t('qt_case_review_logs'), (case_id, action, D.my_name(), remark, D.now()))
    flash({'submit': '已提交评审', 'approve': '评审通过', 'reject': '已打回'}[action], 'success')
    return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='cases'))


# ==================== 导入导出 ====================
@blueprint.route('/template/<kind>.xlsx')
def template(kind):
    if kind not in ('requirements', 'test-points', 'req-points', 'test-cases'):
        flash('模板类型不合法', 'error')
        return redirect(url_for('quality_testing.index'))
    data = X.build_template(kind)
    names = {'requirements': '需求导入模板', 'test-points': '测试点导入模板',
             'req-points': '需求与测试点合并导入模板', 'test-cases': '用例导入模板'}
    return send_file(io.BytesIO(data), as_attachment=True, download_name=names[kind] + '.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


def _import_log(cid, kind, stats):
    D.run('INSERT INTO %s(source, stats, created_at) VALUES (?,?,?)' % D.t('qt_migrations'),
          ('campaign:%s:%s' % (cid, kind), json.dumps(stats, ensure_ascii=False), D.now()))


@blueprint.route('/campaigns/<int:cid>/import/<kind>', methods=['POST'])
def import_file(cid, kind):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    fs = request.files.get('file')
    if not fs or not fs.filename:
        flash('请选择 Excel 文件', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='imports'))
    data = fs.read()
    if len(data) > 30 * 1024 * 1024:
        flash('导入文件不能超过 30MB', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='imports'))
    try:
        if kind == 'requirements':
            stats = _import_requirements(cid, data)
        elif kind == 'test-points':
            stats = _import_points(cid, data)
        elif kind == 'req-points':
            stats = _import_req_points(cid, data)
        elif kind == 'test-cases':
            stats = _import_cases(cid, data)
        else:
            flash('导入类型不合法', 'error')
            return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='imports'))
    except Exception as e:
        flash('解析失败：%s（请确认文件为 .xlsx 且首行是表头）' % e, 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab='imports'))
    _import_log(cid, kind, stats)
    D.link_demand(cid)
    for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)):
        D.sync_round(r['id'])
    flash('导入完成：新增 %(created)d 条、更新 %(updated)d 条、跳过 %(skipped)d 条' % stats, 'success')
    tab = {'requirements': 'reqs', 'test-points': 'points', 'req-points': 'points', 'test-cases': 'cases'}[kind]
    return redirect(url_for('quality_testing.campaign_detail', cid=cid, tab=tab))


def _upsert_requirement(cid, item):
    code = (item.get('code') or '').strip()
    title = (item.get('title') or '').strip()
    old = None
    if code:
        old = D.one('SELECT * FROM %s WHERE campaign_id=? AND code=? AND deleted_at IS NULL' % D.t('qt_requirements'), (cid, code))
    elif title:
        old = D.one('SELECT * FROM %s WHERE campaign_id=? AND title=? AND deleted_at IS NULL' % D.t('qt_requirements'), (cid, title))
    payload = {
        'title': title or (old or {}).get('title') or '',
        'description': item.get('description') if item.get('description') is not None else (old or {}).get('description') or '',
        'priority': item.get('priority') or (old or {}).get('priority') or '中',
        'req_type': item.get('req_type') if item.get('req_type') is not None else (old or {}).get('req_type') or '',
        'source': item.get('source') if item.get('source') is not None else (old or {}).get('source') or '',
        'system_type': item.get('system_type') if item.get('system_type') is not None else (old or {}).get('system_type') or '',
        'module': item.get('module') if item.get('module') is not None else (old or {}).get('module') or '',
        'acceptance': item.get('acceptance') if item.get('acceptance') is not None else (old or {}).get('acceptance') or '',
        'developer': item.get('developer') if item.get('developer') is not None else (old or {}).get('developer') or '',
        'tester': item.get('tester') if item.get('tester') is not None else (old or {}).get('tester') or '',
    }
    if old:
        D.run('UPDATE %s SET title=?, description=?, priority=?, req_type=?, source=?, system_type=?, module=?, '
              'developer=?, tester=?, acceptance=?, updated_at=? WHERE id=?' % D.t('qt_requirements'),
              (payload['title'], payload['description'], payload['priority'], payload['req_type'], payload['source'],
               payload['system_type'], payload['module'], payload['developer'], payload['tester'],
               payload['acceptance'], D.now(), old['id']))
        return old['id'], False
    rid = D.run('INSERT INTO %s(campaign_id, code, title, description, priority, req_type, source, system_type, module, '
                'developer, tester, acceptance, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)'
                % D.t('qt_requirements'),
                (cid, code or D.next_code('requirement'), payload['title'], payload['description'], payload['priority'],
                 payload['req_type'], payload['source'], payload['system_type'], payload['module'],
                 payload['developer'], payload['tester'], payload['acceptance'], D.now(), D.now()))
    return rid, True


def _import_requirements(cid, data):
    created = updated = skipped = 0
    for item in X.parse_requirements(data):
        if not (item.get('code') or item.get('title')):
            skipped += 1
            continue
        _, is_new = _upsert_requirement(cid, item)
        created += 1 if is_new else 0
        updated += 0 if is_new else 1
    return {'created': created, 'updated': updated, 'skipped': skipped}


def _import_points(cid, data):
    created = updated = skipped = 0
    for item in X.parse_test_points(data):
        title = (item.get('title') or '').strip()
        if not title:
            skipped += 1
            continue
        key = (item.get('requirement_code') or '').strip()
        req = D.one('SELECT * FROM %s WHERE campaign_id=? AND (code=? OR title=?) AND deleted_at IS NULL'
                    % D.t('qt_requirements'), (cid, key, key)) if key else None
        pcode = (item.get('code') or '').strip()
        if pcode:
            old = D.one('SELECT * FROM %s WHERE campaign_id=? AND code=? AND deleted_at IS NULL'
                        % D.t('qt_points'), (cid, pcode))
        else:
            old = D.one('SELECT * FROM %s WHERE campaign_id=? AND title=? AND deleted_at IS NULL'
                        % D.t('qt_points'), (cid, title))
        if old:
            D.run('UPDATE %s SET requirement_id=?, title=?, design_method=?, expected=?, updated_at=? WHERE id=?'
                  % D.t('qt_points'),
                  ((req or {}).get('id') or old['requirement_id'], title, (item.get('design_method') or '').strip(),
                   (item.get('expected') or '').strip(), D.now(), old['id']))
            updated += 1
        else:
            D.run('INSERT INTO %s(campaign_id, code, requirement_id, title, design_method, expected, created_at, updated_at) '
                  'VALUES (?,?,?,?,?,?,?,?)' % D.t('qt_points'),
                  (cid, (item.get('code') or '').strip() or D.next_code('point'), (req or {}).get('id') or 0, title,
                   (item.get('design_method') or '').strip(), (item.get('expected') or '').strip(), D.now(), D.now()))
            created += 1
    return {'created': created, 'updated': updated, 'skipped': skipped}


def _import_req_points(cid, data):
    created = updated = skipped = 0
    for item in X.parse_req_points(data):
        if not (item.get('req_code') or item.get('req_title')):
            skipped += 1
            continue
        req_id, is_new = _upsert_requirement(cid, {
            'code': item.get('req_code'), 'title': item.get('req_title'), 'description': item.get('req_description'),
            'priority': item.get('req_priority'), 'req_type': item.get('req_type'), 'source': item.get('req_source'),
            'system_type': item.get('system_type'), 'module': item.get('req_module'),
            'developer': item.get('developer'), 'tester': item.get('tester'),
            'acceptance': item.get('req_acceptance')})
        created += 1 if is_new else 0
        updated += 0 if is_new else 1
        p_title = (item.get('point_title') or '').strip()
        if not p_title:
            continue
        old = D.one('SELECT * FROM %s WHERE campaign_id=? AND requirement_id=? AND title=? AND deleted_at IS NULL'
                    % D.t('qt_points'), (cid, req_id, p_title))
        if old:
            D.run('UPDATE %s SET design_method=?, updated_at=? WHERE id=?' % D.t('qt_points'),
                  ((item.get('design_method') or '').strip(), D.now(), old['id']))
        else:
            D.run('INSERT INTO %s(campaign_id, code, requirement_id, title, design_method, created_at, updated_at) '
                  'VALUES (?,?,?,?,?,?,?)' % D.t('qt_points'),
                  (cid, (item.get('point_code') or '').strip() or D.next_code('point'), req_id, p_title,
                   (item.get('design_method') or '').strip(), D.now(), D.now()))
    return {'created': created, 'updated': updated, 'skipped': skipped}


def _import_cases(cid, data):
    created = updated = skipped = 0
    for item in X.parse_test_cases(data):
        title = (item.get('title') or '').strip()
        if not title:
            skipped += 1
            continue
        req_key = (item.get('requirement_title') or '').strip()
        req = D.one('SELECT * FROM %s WHERE campaign_id=? AND (code=? OR title=?) AND deleted_at IS NULL'
                    % D.t('qt_requirements'), (cid, req_key, req_key)) if req_key else None
        point_key = (item.get('test_point_title') or '').strip()
        point = D.one('SELECT * FROM %s WHERE campaign_id=? AND (code=? OR title=?) AND deleted_at IS NULL'
                      % D.t('qt_points'), (cid, point_key, point_key)) if point_key else None
        ccode = (item.get('code') or '').strip()
        if ccode:
            old = D.one('SELECT * FROM %s WHERE campaign_id=? AND code=? AND deleted_at IS NULL'
                        % D.t('qt_cases'), (cid, ccode))
        else:
            old = D.one('SELECT * FROM %s WHERE campaign_id=? AND title=? AND deleted_at IS NULL'
                        % D.t('qt_cases'), (cid, title))
        env = item.get('test_env')
        if old:
            D.run('UPDATE %s SET title=?, ref_code=?, requirement_id=?, point_id=?, priority=?, case_type=?, '
                  'test_env=COALESCE(?, test_env), precondition=?, steps=?, expected=?, updated_at=? WHERE id=?'
                  % D.t('qt_cases'),
                  (title, (item.get('ref_code') or '').strip(), (req or {}).get('id') or old['requirement_id'],
                   (point or {}).get('id') or old['point_id'], (item.get('priority') or '中').strip(),
                   (item.get('case_type') or '').strip(), env, (item.get('precondition') or '').strip(),
                   (item.get('steps') or '').strip(), (item.get('expected') or '').strip(), D.now(), old['id']))
            updated += 1
        else:
            D.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, case_type, '
                  'test_env, precondition, steps, expected, review_status, created_at, updated_at) '
                  'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,"draft",?,?)' % D.t('qt_cases'),
                  (cid, (item.get('code') or '').strip() or D.next_code('case'), (item.get('ref_code') or '').strip(),
                   title, (req or {}).get('id') or 0, (point or {}).get('id') or 0,
                   (item.get('priority') or '中').strip(), (item.get('case_type') or '').strip(),
                   env or item.get('module') or '', (item.get('precondition') or '').strip(),
                   (item.get('steps') or '').strip(), (item.get('expected') or '').strip(), D.now(), D.now()))
            created += 1
    return {'created': created, 'updated': updated, 'skipped': skipped}


@blueprint.route('/campaigns/<int:cid>/export/<kind>')
def export_kind(cid, kind):
    c = _campaign_or_404(cid)
    if not c:
        return redirect(url_for('quality_testing.campaigns'))
    if kind == 'requirements':
        rows = D.q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NULL ORDER BY id' % D.t('qt_requirements'), (cid,))
        data = X.build_sheet(X.REQUIREMENT_COLUMNS,
                             [[r['code'], r['title'], r['description'], r['priority'], r['req_type'], r['module'],
                               r['acceptance'], r['source'], r['system_type']] for r in rows], '需求')
        name = '需求导出.xlsx'
    elif kind == 'req-points':
        rows = D.q('SELECT p.*, r.code AS req_code, r.title AS req_title, r.description, r.acceptance, r.priority, '
                   'r.req_type, r.source, r.system_type, r.module, r.developer, r.tester FROM %s p LEFT JOIN %s r '
                   'ON r.id=p.requirement_id WHERE p.campaign_id=? AND p.deleted_at IS NULL ORDER BY p.requirement_id, p.id'
                   % (D.t('qt_points'), D.t('qt_requirements')), (cid,))
        data = X.build_sheet(X.REQ_POINT_COLUMNS,
                             [[r['req_code'], r['req_title'], r['description'] or '', r['acceptance'] or '', r['priority'] or '',
                               r['req_type'] or '', r['source'] or '', r['system_type'] or '', r['module'] or '',
                               r['developer'] or '', r['tester'] or '', r['code'], r['title'], r['design_method'] or '']
                              for r in rows], '需求与测试点')
        name = '需求与测试点导出.xlsx'
    elif kind == 'cases':
        rows = D.q('SELECT cs.*, r.title AS req_title, p.title AS point_title FROM %s cs LEFT JOIN %s r ON r.id=cs.requirement_id '
                   'LEFT JOIN %s p ON p.id=cs.point_id WHERE cs.campaign_id=? AND cs.deleted_at IS NULL ORDER BY cs.id'
                   % (D.t('qt_cases'), D.t('qt_requirements'), D.t('qt_points')), (cid,))
        data = X.build_sheet(X.CASE_COLUMNS,
                             [[r['code'], r['title'], r['req_title'] or '', r['point_title'] or '', r['priority'],
                               r['case_type'], r['test_env'], r['precondition'], r['steps'], r['expected'], r['ref_code']]
                              for r in rows], '用例')
        name = '用例导出.xlsx'
    else:
        flash('导出类型不合法', 'error')
        return redirect(url_for('quality_testing.campaign_detail', cid=cid))
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@blueprint.route('/rounds/<int:rid>/export/executions')
def export_executions(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('quality_testing.index'))
    case_ids = D.effective_case_ids(rid)
    rows = []
    if case_ids:
        marks = ','.join('?' * len(case_ids))
        cases = D.q('SELECT cs.*, r.code AS req_code, r.title AS req_title FROM %s cs LEFT JOIN %s r ON r.id=cs.requirement_id '
                    'WHERE cs.id IN (%s) ORDER BY cs.id' % (D.t('qt_cases'), D.t('qt_requirements'), marks), tuple(case_ids))
        execs = {x['case_id']: x for x in D.q('SELECT * FROM %s WHERE round_id=?' % D.t('qt_executions'), (rid,))}
        for c in cases:
            e = execs.get(c['id']) or {}
            rows.append([c['req_code'] or '', c['req_title'] or '', c['code'], c['title'], c['priority'],
                         D.RESULT_LABEL.get(e.get('result') or 'notrun', '未执行'),
                         e.get('executor') or '', e.get('exec_date') or '', (e.get('actual') or '')[:500],
                         e.get('bug_no') or '', e.get('remark') or ''])
    data = X.build_sheet(['需求编号', '需求标题', '用例编号', '用例标题', '优先级', '结果', '执行人', '执行日期', '实际结果', '缺陷', '备注'],
                         rows, '执行结果')
    name = '执行结果_%s_%s.xlsx' % (r['campaign'].get('product_code') or 'QT', (r['version_no'] or rid))
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ==================== 缺陷库 ====================
@blueprint.route('/bugs')
def bugs():
    cid = request.args.get('campaign') or ''
    status = request.args.get('status') or ''
    q = (request.args.get('q') or '').strip()
    sql = ('SELECT d.*, c.name AS campaign_name, cs.title AS case_title, r.title AS req_title, rd.version_no '
           'FROM %s d LEFT JOIN %s c ON c.id=d.campaign_id LEFT JOIN %s cs ON cs.id=d.case_id '
           'LEFT JOIN %s r ON r.id=d.requirement_id LEFT JOIN %s rd ON rd.id=d.round_id WHERE 1=1'
           % (D.t('qt_defects'), D.t('qt_campaigns'), D.t('qt_cases'), D.t('qt_requirements'), D.t('qt_rounds')))
    args = []
    if cid:
        sql += ' AND d.campaign_id=?'
        args.append(cid)
    if status:
        sql += ' AND d.status=?'
        args.append(status)
    if q:
        sql += ' AND (d.description LIKE ? OR d.zentao_url LIKE ? OR cs.title LIKE ?)'
        args += ['%' + q + '%'] * 3
    sql += ' ORDER BY CASE d.status WHEN "待定位" THEN 0 WHEN "待修复" THEN 1 ELSE 2 END, d.id DESC'
    rows = D.q(sql, args)
    counts = {s: D.scalar('SELECT COUNT(*) FROM %s WHERE status=?' % D.t('qt_defects'), (s,)) for s in D.DEFECT_STATUS}
    counts['all'] = sum(counts.values())
    camps = D.q('SELECT id, name FROM %s ORDER BY id DESC' % D.t('qt_campaigns'))
    return render_template('qt_bugs.html', **_ctx(page='bugs', rows=rows, counts=counts, cid=cid,
                                                  status=status, q=q, camps=camps))


@blueprint.route('/bugs/new', methods=['POST'])
def bug_new():
    if D.role() not in ('admin', 'user'):
        return _deny('访客不能登记缺陷')
    desc = (request.form.get('description') or '').strip()
    if not desc:
        flash('缺陷描述必填', 'error')
        return redirect(url_for('quality_testing.bugs'))
    cid = int(request.form.get('campaign_id') or 0)
    rid = int(request.form.get('round_id') or 0)
    req_id = int(request.form.get('requirement_id') or 0)
    status = (request.form.get('status') or '待修复').strip()
    if status not in D.DEFECT_STATUS:
        flash('缺陷状态不合法', 'error')
        return redirect(url_for('quality_testing.bugs'))
    if (rid or req_id) and not cid:
        flash('关联迭代 / 需求前请先选择任务', 'error')
        return redirect(url_for('quality_testing.bugs'))
    if cid:
        c = _campaign_or_404(cid)
        if not c or not D.can_edit(c):
            return _deny('只能给自己有编辑权限的任务登记缺陷')
        if rid and not D.one('SELECT 1 FROM %s WHERE id=? AND campaign_id=?' % D.t('qt_rounds'), (rid, cid)):
            flash('迭代不属于所选任务', 'error')
            return redirect(url_for('quality_testing.bugs'))
        if req_id and not D.one('SELECT 1 FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL'
                                % D.t('qt_requirements'), (req_id, cid)):
            flash('需求不属于所选任务', 'error')
            return redirect(url_for('quality_testing.bugs'))
    D.run('INSERT INTO %s(campaign_id, round_id, requirement_id, case_id, description, zentao_url, status, created_by, '
          'created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)' % D.t('qt_defects'),
          (cid, rid, req_id, 0, desc, _safe_url(request.form.get('zentao_url')), status,
           D.my_name(), D.now(), D.now()))
    flash('缺陷已登记', 'success')
    return redirect(url_for('quality_testing.bugs', campaign=cid or ''))


@blueprint.route('/bugs/<int:bid>/update', methods=['POST'])
def bug_update(bid):
    b = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
    if not b:
        return redirect(url_for('quality_testing.bugs'))
    if D.role() not in ('admin', 'user'):
        return _deny('访客只能查看缺陷')
    camp = _campaign_or_404(b.get('campaign_id') or 0) if b.get('campaign_id') else None
    if camp and not D.can_edit(camp):
        return _deny('只能修改自己有编辑权限的任务下的缺陷')
    if not D.is_admin() and b.get('created_by') not in (D.me(), D.my_name(), '自动'):
        return _deny('只能修改自己登记的缺陷')
    f = request.form
    status = (f.get('status') or b['status']).strip()
    if status not in D.DEFECT_STATUS:
        flash('缺陷状态不合法', 'error')
        return redirect(url_for('quality_testing.bugs'))
    D.run('UPDATE %s SET description=?, zentao_url=?, status=?, updated_at=? WHERE id=?' % D.t('qt_defects'),
          ((f.get('description') or b['description']).strip(), _safe_url(f.get('zentao_url')),
           status, D.now(), bid))
    if b.get('round_id'):
        D.sync_round(b['round_id'])
    flash('缺陷已更新', 'success')
    return redirect(url_for('quality_testing.bugs'))


@blueprint.route('/bugs/<int:bid>/delete', methods=['POST'])
def bug_delete(bid):
    b = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
    if not b:
        return redirect(url_for('quality_testing.bugs'))
    if b.get('created_by') == '自动':
        if D.role() not in ('admin', 'user'):
            return _deny('访客只能查看缺陷')
        camp = _campaign_or_404(b.get('campaign_id') or 0) if b.get('campaign_id') else None
        if camp and not D.can_edit(camp):
            return _deny('只能处理自己有编辑权限的任务下的缺陷')
        if b.get('exec_id'):
            D.run('INSERT OR REPLACE INTO %s(exec_id, created_by, created_at) VALUES (?,?,?)'
                  % D.t('qt_defect_mutes'), (b['exec_id'], D.me(), D.now()))
        D.run('DELETE FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
        flash('缺陷已删除，后续同步不会再自动重建', 'success')
        return redirect(url_for('quality_testing.bugs'))
    if not D.is_admin() and b.get('created_by') not in (D.me(), D.my_name()):
        return _deny('只能删除自己登记的缺陷')
    D.run('DELETE FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
    flash('缺陷已删除', 'success')
    return redirect(url_for('quality_testing.bugs'))


# ==================== 用例库 ====================
@blueprint.route('/library')
def library():
    cid = request.args.get('campaign') or ''
    kind = request.args.get('kind') or 'cases'
    q = (request.args.get('q') or '').strip()
    camps = D.q('SELECT id, name, product_code, target_version FROM %s ORDER BY id DESC' % D.t('qt_campaigns'))
    args, where = [], ''
    if cid:
        where += ' AND x.campaign_id=?'
        args.append(cid)
    if q:
        where += ' AND (x.title LIKE ? OR x.code LIKE ?)'
        args += ['%' + q + '%'] * 2
    if kind == 'cases':
        rows = D.q('SELECT x.*, c.name AS campaign_name, r.code AS req_code, r.title AS req_title, p.title AS point_title '
                   'FROM %s x LEFT JOIN %s c ON c.id=x.campaign_id LEFT JOIN %s r ON r.id=x.requirement_id '
                   'LEFT JOIN %s p ON p.id=x.point_id WHERE x.deleted_at IS NULL %s ORDER BY x.id DESC LIMIT 500'
                   % (D.t('qt_cases'), D.t('qt_campaigns'), D.t('qt_requirements'), D.t('qt_points'), where), args)
    elif kind == 'requirements':
        rows = D.q('SELECT x.*, c.name AS campaign_name, (SELECT COUNT(*) FROM %s p WHERE p.requirement_id=x.id AND p.deleted_at IS NULL) points, '
                   '(SELECT COUNT(*) FROM %s cs WHERE cs.requirement_id=x.id AND cs.deleted_at IS NULL) cases '
                   'FROM %s x LEFT JOIN %s c ON c.id=x.campaign_id WHERE x.deleted_at IS NULL %s ORDER BY x.id DESC LIMIT 500'
                   % (D.t('qt_points'), D.t('qt_cases'), D.t('qt_requirements'), D.t('qt_campaigns'), where), args)
    else:
        kind = 'points'
        rows = D.q('SELECT x.*, c.name AS campaign_name, r.code AS req_code, r.title AS req_title '
                   'FROM %s x LEFT JOIN %s c ON c.id=x.campaign_id LEFT JOIN %s r ON r.id=x.requirement_id '
                   'WHERE x.deleted_at IS NULL %s ORDER BY x.id DESC LIMIT 500'
                   % (D.t('qt_points'), D.t('qt_campaigns'), D.t('qt_requirements'), where), args)
    return render_template('qt_library.html', **_ctx(page='library', rows=rows, kind=kind, cid=cid, q=q, camps=camps))


# ==================== 分析 ====================
@blueprint.route('/analytics')
def analytics():
    def _int_arg(name):
        try:
            return max(int(request.args.get(name) or 0), 0)
        except (TypeError, ValueError):
            return 0
    cid = _int_arg('campaign')
    rid = _int_arg('round')
    camps = D.q('SELECT id, name, product_code, target_version FROM %s ORDER BY id DESC' % D.t('qt_campaigns'))
    rounds = D.q('SELECT id, campaign_id, name, version_no, status FROM %s WHERE 1=1 %s ORDER BY id DESC'
                 % (D.t('qt_rounds'), 'AND campaign_id=?' if cid else ''), (cid,) if cid else ())
    base = 'WHERE 1=1'
    args = []
    if rid:
        base += ' AND e.round_id=?'
        args.append(rid)
    elif cid:
        base += ' AND r.campaign_id=?'
        args.append(cid)
    total = D.scalar('SELECT COUNT(*) FROM %s e JOIN %s r ON r.id=e.round_id %s'
                     % (D.t('qt_executions'), D.t('qt_rounds'), base), args)
    agg = {x['result']: x['c'] for x in D.q('SELECT e.result, COUNT(*) c FROM %s e JOIN %s r ON r.id=e.round_id %s GROUP BY e.result'
                                            % (D.t('qt_executions'), D.t('qt_rounds'), base), args)}
    donut = charts.donut([('通过', agg.get('pass', 0), '#0f9d58'), ('不通过', agg.get('fail', 0), '#dc2626'),
                          ('阻塞', agg.get('blocked', 0), '#f59e0b')],
                         center_label=str(agg.get('pass', 0)), center_sub='通过')
    by_req = D.q('SELECT COALESCE(req.title, "未关联需求") label, COUNT(*) total, '
                 'SUM(CASE WHEN e.result="fail" THEN 1 ELSE 0 END) f '
                 'FROM %s e JOIN %s r ON r.id=e.round_id LEFT JOIN %s cs ON cs.id=e.case_id '
                 'LEFT JOIN %s req ON req.id=cs.requirement_id %s '
                 'GROUP BY COALESCE(req.title, "未关联需求") HAVING f > 0 ORDER BY f DESC LIMIT 12'
                 % (D.t('qt_executions'), D.t('qt_rounds'), D.t('qt_cases'), D.t('qt_requirements'), base), args)
    fail_bars = charts.bars([(x['label'], x['f'], '共 %d 条执行' % x['total']) for x in by_req],
                            color_fn=lambda v, i: '#dc2626')
    by_exec = D.q('SELECT COALESCE(NULLIF(e.executor, ""), "未填写") label, COUNT(*) total, '
                  'SUM(CASE WHEN e.result="pass" THEN 1 ELSE 0 END) p FROM %s e JOIN %s r ON r.id=e.round_id %s '
                  'GROUP BY COALESCE(NULLIF(e.executor, ""), "未填写") ORDER BY total DESC LIMIT 12'
                  % (D.t('qt_executions'), D.t('qt_rounds'), base), args)
    exec_bars = charts.bars([(x['label'], x['total'],
                              '通过率 %d%%' % round(x['p'] * 100.0 / x['total']) if x['total'] else '') for x in by_exec])
    defect_base = 'WHERE 1=1'
    dargs = []
    if rid:
        defect_base += ' AND round_id=?'
        dargs.append(rid)
    elif cid:
        defect_base += ' AND campaign_id=?'
        dargs.append(cid)
    dagg = {x['status']: x['c'] for x in D.q('SELECT status, COUNT(*) c FROM %s %s GROUP BY status'
                                             % (D.t('qt_defects'), defect_base), dargs)}
    defect_donut = charts.donut([('待定位', dagg.get('待定位', 0), '#7c3aed'), ('待修复', dagg.get('待修复', 0), '#dc2626'),
                                 ('已解决', dagg.get('已解决', 0), '#0f9d58')],
                                center_label=str(sum(dagg.values())), center_sub='缺陷')
    round_rows = []
    for r in D.q('SELECT * FROM %s WHERE 1=1 %s ORDER BY id DESC LIMIT 20'
                 % (D.t('qt_rounds'), 'AND campaign_id=?' if cid and not rid else ''),
                 (cid,) if cid and not rid else ()):
        st = D.round_stats(r['id'])
        st['row'] = r
        round_rows.append(st)
    rate = round(agg.get('pass', 0) * 100.0 / total, 1) if total else 0
    return render_template('qt_analytics.html', **_ctx(page='analytics', camps=camps, rounds=rounds, cid=cid, rid=rid,
                                                       total=total, agg=agg, rate=rate, donut=donut,
                                                       fail_bars=fail_bars, exec_bars=exec_bars,
                                                       defect_donut=defect_donut, dagg=dagg, round_rows=round_rows))


# ==================== 设置 ====================
@blueprint.route('/settings')
def settings():
    from app import get_db as main_db
    try:
        users = [dict(r) for r in main_db().execute(
            'SELECT username, display_name, role, department FROM users WHERE COALESCE(deleted,0)=0 ORDER BY id').fetchall()]
    except Exception:
        users = []
    mem = {m['username']: m for m in D.members()}
    for u in users:
        u['qt_role'] = (mem.get(u['username']) or {}).get('qt_role') or ('admin' if u['role'] in ('admin', 'platform_admin') else 'user')
        u['qt_display'] = (mem.get(u['username']) or {}).get('display_name') or u['display_name']
    migrations = D.q('SELECT * FROM %s ORDER BY id DESC LIMIT 20' % D.t('qt_migrations'))
    stats = {
        'campaigns': D.scalar('SELECT COUNT(*) FROM %s' % D.t('qt_campaigns')),
        'rounds': D.scalar('SELECT COUNT(*) FROM %s' % D.t('qt_rounds')),
        'reqs': D.scalar('SELECT COUNT(*) FROM %s WHERE deleted_at IS NULL' % D.t('qt_requirements')),
        'points': D.scalar('SELECT COUNT(*) FROM %s WHERE deleted_at IS NULL' % D.t('qt_points')),
        'cases': D.scalar('SELECT COUNT(*) FROM %s WHERE deleted_at IS NULL' % D.t('qt_cases')),
        'execs': D.scalar('SELECT COUNT(*) FROM %s' % D.t('qt_executions')),
        'defects': D.scalar('SELECT COUNT(*) FROM %s' % D.t('qt_defects')),
    }
    return render_template('qt_settings.html', **_ctx(page='settings', users=users, migrations=migrations, stats=stats))


@blueprint.route('/settings/members', methods=['POST'])
def settings_members():
    if not D.is_admin():
        return _deny('只有测试管理员可以调整成员角色')
    for name in request.form.getlist('username'):
        role = request.form.get('role_' + name) or 'user'
        if role not in ('admin', 'user', 'guest'):
            role = 'user'
        D.upsert_member(name, request.form.get('display_' + name) or '', role)
    flash('成员角色已保存（平台管理员始终拥有测试管理员权限）', 'success')
    return redirect(url_for('quality_testing.settings'))


@blueprint.route('/settings/sync', methods=['POST'])
def settings_sync():
    if not D.is_admin():
        return _deny('只有测试管理员可以执行全量同步')
    for c in D.q('SELECT id FROM %s' % D.t('qt_campaigns')):
        D.link_demand(c['id'])
    n = 0
    for r in D.q('SELECT id FROM %s' % D.t('qt_rounds')):
        D.sync_round(r['id'])
        n += 1
    flash('已刷新 %d 个迭代的批次投影，并重新按标题/版本关联平台需求工单' % n, 'success')
    return redirect(url_for('quality_testing.settings'))


# ==================== 兼容：批次详情 ====================
@blueprint.route('/batch/<int:bid>')
def batch_detail(bid):
    b = D.one('SELECT * FROM %s WHERE id=?' % D.t('dt_batches'), (bid,))
    if not b:
        flash('批次不存在', 'error')
        return redirect(url_for('quality_testing.index'))
    if b.get('round_id'):
        return redirect(url_for('quality_testing.round_detail', rid=b['round_id'], tab='exec'))
    items = D.q('SELECT * FROM %s WHERE batch_id=? ORDER BY id' % D.t('dt_items'), (bid,))
    return render_template('qt_batch.html', **_ctx(page='overview', b=b, items=items))


# ==================== 数据开放（OpenAPI v1，只读） ====================
OPENAPI_TABLES = [
    ('qt_campaigns', '转测任务', ['id', 'name', 'product_code', 'target_version', 'owner', 'status', 'created_by', 'created_at']),
    ('qt_rounds', '迭代版本', ['id', 'campaign_id', 'name', 'version_no', 'iteration_no', 'status', 'conclusion', 'created_at']),
    ('qt_requirements', '需求池', ['id', 'campaign_id', 'code', 'title', 'priority', 'module', 'demand_no', 'created_at']),
    ('qt_points', '测试点', ['id', 'campaign_id', 'requirement_id', 'code', 'title', 'design_method']),
    ('qt_cases', '用例库', ['id', 'campaign_id', 'code', 'ref_code', 'title', 'requirement_id', 'priority', 'case_type', 'review_status']),
    ('qt_executions', '执行结果', ['id', 'round_id', 'case_id', 'result', 'executor', 'exec_date', 'bug_no', 'defect_status']),
    ('qt_defects', '缺陷', ['id', 'campaign_id', 'round_id', 'requirement_id', 'case_id', 'description', 'zentao_url', 'status']),
    ('dt_batches', '平台测试批次', ['id', 'batch_no', 'name', 'version_no', 'product_code', 'status',
                                 'total', 'passed', 'failed', 'blocked', 'round_id']),
]


@blueprint.route('/__openapi/datasets')
def openapi_datasets():
    tables = []
    for logical, label, fields in OPENAPI_TABLES:
        name = D.t(logical)
        try:
            cnt = D.scalar('SELECT COUNT(*) FROM %s' % name)
        except Exception:
            cnt = 0
        tables.append({'name': logical, 'label': label, 'fields': fields, 'count': cnt})
    return jsonify({'openapi': 'v1', 'plugin': PID, 'tables': tables})


@blueprint.route('/__openapi/rows')
def openapi_rows():
    logical = request.args.get('table') or ''
    allowed = {x[0]: x[2] for x in OPENAPI_TABLES}
    if logical not in allowed:
        return jsonify({'error': 'unknown table', 'tables': list(allowed)}), 400
    try:
        limit = min(max(int(request.args.get('limit') or 200), 1), 1000)
        offset = max(int(request.args.get('offset') or 0), 0)
    except ValueError:
        limit, offset = 200, 0
    table = D.t(logical)
    fields = [r[1] for r in D.db().execute('PRAGMA table_info(%s)' % table)]
    where = ' WHERE deleted_at IS NULL' if 'deleted_at' in fields else ''
    rows = D.q('SELECT * FROM %s%s LIMIT ? OFFSET ?' % (table, where), (limit, offset))
    total = D.scalar('SELECT COUNT(*) FROM %s%s' % (table, where))
    keep = allowed[logical]
    return jsonify({'table': logical, 'fields': fields, 'rows': [{k: r.get(k) for k in keep} for r in rows],
                    'total': total, 'limit': limit, 'offset': offset})
