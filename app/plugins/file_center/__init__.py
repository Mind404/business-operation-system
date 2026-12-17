# -*- coding: utf-8 -*-
"""资料中心（file_center）· 全平台业务文件索引 + 版本测试报告 + 发布资料包。

边界：
- 旧插件零代码改动、旧库只读、旧文件不移动；
- 本插件只写 app/data/file_center.db 与 plugins/file_center/uploads/releases；
- 文件下载跳原插件路由，继承原权限。
"""
import json
import os
import sqlite3

from flask import (abort, current_app, flash, jsonify, redirect, render_template, request, send_file,
                   session, url_for)

from plugin_system import log_operation
from plugins.base import make_blueprint
from . import bundle as bundle_mod
from . import integrity as integrity_mod
from . import trace as trace_mod
from .db import abspath, app_root, connect, ensure_schema, event, json_load, now, rel
from .sources import health, scan_all
from .worker import start_worker

blueprint = make_blueprint('file_center', __name__, url_prefix='/file_center')

manifest = {
    'id': 'file_center',
    'name': '资料中心',
    'icon': '🗂️',
    'group': '业务插件',
    'core': False,
    'version': '17.9.22.0',
    'min_role': 'user',
    'description': '全平台业务文件索引、版本测试报告与发布资料包；按版本汇总版本说明、测试报告、版本文件与闭环证据，支持来源与关键节点追溯',
    'endpoint': 'file_center.index',
    'url_prefix': '/file_center',
    'source': 'builtin',
    'bundled': True,
    'data': {'mode': 'own_db'},
    'tables': ['fc_files', 'fc_links', 'fc_events', 'fc_bundles', 'fc_bundle_items', 'fc_traces', 'fc_scan_state', 'fc_checks'],
    'menu': [
        {'name': '总览', 'endpoint': 'file_center.index', 'icon': '🏠'},
        {'name': '全部资料', 'endpoint': 'file_center.files', 'icon': '🗂️'},
        {'name': '版本与资料包', 'endpoint': 'file_center.versions', 'icon': '📦'},
        {'name': '发布资料包', 'endpoint': 'file_center.bundles', 'icon': '🧾'},
        {'name': '数据源健康', 'endpoint': 'file_center.health', 'icon': '🩺'},
        {'name': '审计与完整性', 'endpoint': 'file_center.audit', 'icon': '🛡️'},
    ],
    'openapi': 1,
    'data_open': {
        'ai_readable': True,
        'tables': ['fc_files', 'fc_bundles', 'fc_events'],
        'description': ('fc_files 一行=一个被索引的文件（source_plugin 来源插件，source_type 来源类型，category 分类，'
                        'title 展示名，business_no 业务单号，product_code/version_no 归属，status active/missing（动态报告只存下载链接，不参与物理文件核验），'
                        'source_url 原插件下载入口，context_json 业务上下文）；'
                        'fc_bundles 一行=一个版本资料包（phase review/final，status review/frozen/stale/incomplete/failed，'
                        'bundle_no 资料包编号，sha256/size 包文件，missing_json 缺失项）；'
                        'fc_events 一行=一次资料事件（indexed/missing/recovered/content_changed/bundle_created/bundle_frozen/download）；'
                        'fc_traces 一行=一次版本/需求履历快照（kind=version/demand，snapshot_json 只读快照，html_path 独立 HTML，'
                        'source=release 发布冻结/post 事后补档）'),
    },
}


# --------------------------------------------------------------------------
# 基础
# --------------------------------------------------------------------------
SOURCE_LABELS = {
    'demand_order': '需求工单',
    'wbs': 'WBS 计划',
    'dept_testing': '部门测试',
    'version_plan': '版本规划',
    'shared_info': '共享信息',
    'file_system': '目录兜底',
    'file_center': '资料中心生成',
}


@blueprint.app_context_processor
def _fc_context():
    return {'fc_source_label': lambda x: SOURCE_LABELS.get(x or '', x or '未知')}


def _op():
    return session.get('username') or 'system'


def _ready():
    ensure_schema()
    try:
        con = connect()
        n = con.execute('SELECT COUNT(*) FROM fc_files').fetchone()[0]
        scanned = con.execute("SELECT id FROM fc_scan_state WHERE source='scan' AND status='ok'").fetchone()
        con.close()
        if n == 0 and not scanned:
            scan_all()
    except Exception:
        pass
    try:
        start_worker(current_app._get_current_object())
    except Exception:
        pass


def _db():
    con = connect()
    return con


def _rows(con, sql, args=()):
    return [dict(r) for r in con.execute(sql, args).fetchall()]


def _safe_local(path):
    p = os.path.realpath(abspath(path))
    root = os.path.realpath(app_root())
    if p != root and not p.startswith(root + os.sep):
        abort(403)
    return p


def _send_local(path, name='', inline=False):
    p = _safe_local(path)
    if not os.path.isfile(p):
        abort(404)
    is_html = inline and p.lower().endswith(('.html', '.htm'))
    resp = send_file(p, as_attachment=not inline, download_name=name or os.path.basename(p),
                     mimetype='text/html' if is_html else None)
    if is_html:
        # 上传的 HTML 属于不可信内容，预览时放进沙箱，避免同源脚本读取会话。
        resp.headers['Content-Security-Policy'] = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
        resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp


def _public_context(plugin, ctx):
    """目录兜底文件只展示索引方式，不回显真实上传目录。"""
    if (plugin or '') == 'file_system' and isinstance(ctx, dict):
        return {k: v for k, v in ctx.items() if k not in ('目录', '路径', '存储路径', 'path', 'stored_path')}
    return ctx


def _stats():
    con = _db()
    try:
        total = con.execute('SELECT COUNT(*) FROM fc_files').fetchone()[0]
        active = con.execute("SELECT COUNT(*) FROM fc_files WHERE status='active'").fetchone()[0]
        missing = con.execute("SELECT COUNT(*) FROM fc_files WHERE status='missing'").fetchone()[0]
        bundles = con.execute("SELECT COUNT(*) FROM fc_bundles WHERE status IN ('review','frozen')").fetchone()[0]
        by_source = _rows(con, 'SELECT source_plugin name,COUNT(*) n FROM fc_files GROUP BY source_plugin ORDER BY n DESC')
        by_category = _rows(con, "SELECT category name,COUNT(*) n FROM fc_files WHERE status='active' GROUP BY category ORDER BY n DESC LIMIT 12")
        return {'total': total, 'active': active, 'missing': missing, 'bundles': bundles,
                'by_source': by_source, 'by_category': by_category}
    finally:
        con.close()


@blueprint.route('/')
@blueprint.route('/index')
def index():
    _ready()
    stats = _stats()
    con = _db()
    try:
        recent = _rows(con, "SELECT * FROM fc_files WHERE status='active' ORDER BY id DESC LIMIT 10")
        states = _rows(con, 'SELECT * FROM fc_scan_state ORDER BY source')
        bundles = _rows(con, "SELECT * FROM fc_bundles ORDER BY id DESC LIMIT 5")
    finally:
        con.close()
    pending = [v for v in bundle_mod.version_list() if v.get('status') == '待发布评审' and not v.get('review_bundle')]
    return render_template('fc_index.html', stats=stats, recent=recent, states=states, bundles=bundles,
                           pending=pending)


@blueprint.route('/files')
def files():
    _ready()
    q = (request.args.get('q') or '').strip()
    plugin = (request.args.get('plugin') or '').strip()
    # 默认只看有业务归属的文件；目录扫描兜底文件单独成“目录兜底”入口，不混在业务页签里。
    category = (request.args.get('category') or '').strip()
    # “全部资料”默认展示全部状态，否则缺失资料会把来源页签隐藏，看起来像没有分类。
    status = (request.args['status'] if 'status' in request.args else 'active').strip()
    product = (request.args.get('product') or '').strip()
    version = (request.args.get('version') or '').strip()
    try:
        page = max(int(request.args.get('page') or 1), 1)
    except (TypeError, ValueError):
        page = 1
    size = 60
    # 先算不包含来源页签、也不包含状态的公共条件：来源页签要同时显示“在库/缺失”，
    # 否则切到“在库”时，全部缺失的来源会整块消失，看起来像分类没生效。
    base_where, base_args = ['1=1'], []
    if category:
        base_where.append('category=?'); base_args.append(category)
    if product:
        base_where.append('product_code=?'); base_args.append(product)
    if version:
        base_where.append('version_no=?'); base_args.append(version)
    if q:
        base_where.append('(title LIKE ? OR original_name LIKE ? OR business_no LIKE ? OR owner LIKE ? OR context_json LIKE ?)')
        base_args += ['%' + q + '%'] * 5
    where, args = list(base_where), list(base_args)
    if status:
        where.append('status=?'); args.append(status)
    if plugin == '__all__':
        pass
    elif plugin:
        where.append('source_plugin=?'); args.append(plugin)
    else:
        where.append("COALESCE(source_plugin,'')<>'file_system'")
    con = _db()
    try:
        total = con.execute('SELECT COUNT(*) FROM fc_files WHERE ' + ' AND '.join(where), tuple(args)).fetchone()[0]
        rows = _rows(con, 'SELECT * FROM fc_files WHERE ' + ' AND '.join(where) +
                     ' ORDER BY id DESC LIMIT ? OFFSET ?', tuple(args + [size, (page - 1) * size]))
        source_rows = _rows(con, "SELECT COALESCE(source_plugin,'') v, COALESCE(status,'missing') st, "
                                 "COUNT(*) n FROM fc_files WHERE " + ' AND '.join(base_where) +
                            " GROUP BY COALESCE(source_plugin,''), COALESCE(status,'missing')",
                            tuple(base_args))
        cats = _rows(con, 'SELECT DISTINCT category v FROM fc_files ORDER BY v')
        products = _rows(con, 'SELECT DISTINCT product_code v FROM fc_files WHERE product_code<>\'\' ORDER BY v')
    finally:
        con.close()
    # 每个来源同时给 total / active / missing；0 条来源也保留页签并灰显，避免分类“消失”。
    counts = {}
    for r in source_rows:
        item = counts.setdefault(r['v'], {'all': 0, 'active': 0, 'missing': 0})
        item['all'] += r['n']
        if r['st'] == 'active':
            item['active'] += r['n']
        else:
            item['missing'] += r['n']
    for src in ('demand_order', 'wbs', 'dept_testing', 'version_plan', 'shared_info', 'file_center'):
        counts.setdefault(src, {'all': 0, 'active': 0, 'missing': 0})
    fallback = counts.pop('file_system', {'all': 0, 'active': 0, 'missing': 0})
    fallback_count = fallback['all']
    business_total = sum(x['all'] for x in counts.values())
    business_active = sum(x['active'] for x in counts.values())
    business_missing = sum(x['missing'] for x in counts.values())
    source_tabs = []
    for v, c in counts.items():
        source_tabs.append({'v': v, 'n': c['all'], 'active': c['active'], 'missing': c['missing'],
                            'label': SOURCE_LABELS.get(v, v or '未知来源')})
    source_tabs.sort(key=lambda x: (-x['n'], x['label']))
    pages = max((total + size - 1) // size, 1)
    return render_template('fc_files.html', rows=rows, total=total, page=page, pages=pages,
                           q=q, plugin=plugin, category=category, status=status, product=product, version=version,
                           source_tabs=source_tabs, business_total=business_total, business_active=business_active,
                           business_missing=business_missing,
                           fallback_count=fallback_count, fallback=fallback, cats=cats, products=products)


@blueprint.route('/files/<int:fid>')
def file_detail(fid):
    _ready()
    con = _db()
    try:
        row = con.execute('SELECT * FROM fc_files WHERE id=?', (fid,)).fetchone()
        if not row:
            abort(404)
        f = dict(row)
        links = _rows(con, 'SELECT * FROM fc_links WHERE file_id=? ORDER BY id', (fid,))
        evs = _rows(con, 'SELECT * FROM fc_events WHERE file_id=? ORDER BY id DESC LIMIT 40', (fid,))
    finally:
        con.close()
    f['context'] = _public_context(f.get('source_plugin'), json_load(f.get('context_json'), {}))
    for l in links:
        l['detail'] = _public_context(l.get('plugin'), json_load(l.get('detail_json'), {}))
    return render_template('fc_detail.html', f=f, links=links, events=evs)


def _download_log(f, action='下载'):
    event(file_id=f.get('id'), event_type='download', actor=_op(), detail={'action': action})
    log_operation('资料中心', action, '资料#%s %s' % (f.get('id'), f.get('title') or f.get('original_name')), _op())


@blueprint.route('/files/<int:fid>/download')
def file_download(fid):
    con = _db()
    try:
        row = con.execute('SELECT * FROM fc_files WHERE id=?', (fid,)).fetchone()
        if not row:
            abort(404)
        f = dict(row)
    finally:
        con.close()
    if f.get('status') == 'missing' or not f.get('stored_path'):
        flash('原文件已缺失，无法下载；可查看来源与关键节点。', 'error')
        return redirect(url_for('file_center.file_detail', fid=fid))
    _download_log(f, '下载')
    src = f.get('source_url') or ''
    if src and any(src.startswith(prefix) for prefix in ('/demand_orders/', '/wbs/', '/dept_testing/')):
        return redirect(src)
    return _send_local(f['stored_path'], f.get('original_name') or os.path.basename(f.get('stored_path') or ''))


@blueprint.route('/files/<int:fid>/preview')
def file_preview(fid):
    con = _db()
    try:
        row = con.execute('SELECT * FROM fc_files WHERE id=?', (fid,)).fetchone()
        if not row:
            abort(404)
        f = dict(row)
    finally:
        con.close()
    if not f.get('stored_path') or f.get('status') == 'missing':
        abort(404)
    if (f.get('ext') or '').lower() not in ('.html', '.htm', '.txt', '.pdf', '.png', '.jpg', '.jpeg', '.gif', '.webp'):
        return _send_local(f['stored_path'], f.get('original_name') or '')
    _download_log(f, '预览')
    return _send_local(f['stored_path'], f.get('original_name') or '', inline=True)


@blueprint.route('/versions')
def versions():
    _ready()
    product = (request.args.get('product') or '').strip()
    rows = bundle_mod.version_list()
    if product:
        rows = [x for x in rows if x.get('product_code') == product]
    products = sorted({(x.get('product_code'), x.get('product_name')) for x in bundle_mod.version_list()},
                      key=lambda x: x[1] or '')
    return render_template('fc_versions.html', rows=rows, products=products, product=product)


@blueprint.route('/traces/version/<product>/<version>')
def trace_version(product, version):
    _ready()
    admin_view = session.get('user_role') in ('platform_admin', 'admin') and request.args.get('admin') == '1'
    data, row = trace_mod.resolve_version_trace(product, version, admin=admin_view, audit=False)
    if not data:
        abort(404)
    data['admin'] = admin_view
    data['export_url'] = url_for('file_center.trace_version_export', product=product, version=version)
    data['print_url'] = url_for('file_center.trace_version_print', product=product, version=version)
    data['admin_toggle_url'] = url_for('file_center.trace_version', product=product, version=version,
                                       admin='0' if admin_view else '1')
    data['is_admin'] = session.get('user_role') in ('platform_admin', 'admin')
    return render_template('fc_trace.html', data=data)


@blueprint.route('/traces/version/<product>/<version>/print')
def trace_version_print(product, version):
    _ready()
    data, row = trace_mod.resolve_version_trace(product, version, admin=False, audit=False)
    if not data:
        abort(404)
    data['admin'] = False
    body = trace_mod.render_standalone(data, base_url=request.host_url)
    return body


@blueprint.route('/traces/version/<product>/<version>/export')
def trace_version_export(product, version):
    _ready()
    data, row = trace_mod.resolve_version_trace(product, version, admin=False, audit=False)
    if not data:
        abort(404)
    data['admin'] = False
    if row and row.get('html_path') and os.path.isfile(abspath(row['html_path'])):
        with open(abspath(row['html_path']), encoding='utf-8') as f:
            body = f.read()
        body = trace_mod.absolutize_links(body, request.host_url)
    else:
        body = trace_mod.render_standalone(data, base_url=request.host_url)
    return send_file(__import__('io').BytesIO(body.encode('utf-8')), as_attachment=True,
                     download_name='%s-%s-版本履历.html' % (product, version), mimetype='text/html')


@blueprint.route('/traces/demand/<path:no>')
def trace_demand(no):
    _ready()
    admin_view = session.get('user_role') in ('platform_admin', 'admin') and request.args.get('admin') == '1'
    data, row = trace_mod.resolve_demand_trace(no, admin=admin_view, audit=False)
    if not data:
        abort(404)
    data['admin'] = admin_view
    data['export_url'] = url_for('file_center.trace_demand_export', no=no)
    data['print_url'] = url_for('file_center.trace_demand_print', no=no)
    data['admin_toggle_url'] = url_for('file_center.trace_demand', no=no,
                                       admin='0' if admin_view else '1')
    data['is_admin'] = session.get('user_role') in ('platform_admin', 'admin')
    if data.get('version_no') and data.get('product_code'):
        data['demand_links'] = [{'title': '所属版本 %s' % data['version_no'],
                                 'href': url_for('file_center.trace_version', product=data['product_code'],
                                                 version=data['version_no'])}]
    return render_template('fc_trace.html', data=data)


@blueprint.route('/traces/demand/<path:no>/print')
def trace_demand_print(no):
    _ready()
    data, row = trace_mod.resolve_demand_trace(no, admin=False, audit=False)
    if not data:
        abort(404)
    data['admin'] = False
    return trace_mod.render_standalone(data, base_url=request.host_url)


@blueprint.route('/traces/demand/<path:no>/export')
def trace_demand_export(no):
    _ready()
    data, row = trace_mod.resolve_demand_trace(no, admin=False, audit=False)
    if not data:
        abort(404)
    data['admin'] = False
    if row and row.get('html_path') and os.path.isfile(abspath(row['html_path'])):
        with open(abspath(row['html_path']), encoding='utf-8') as f:
            body = f.read()
        body = trace_mod.absolutize_links(body, request.host_url)
    else:
        body = trace_mod.render_standalone(data, base_url=request.host_url)
    return send_file(__import__('io').BytesIO(body.encode('utf-8')), as_attachment=True,
                     download_name='%s-需求履历.html' % no, mimetype='text/html')


@blueprint.route('/traces/demand/<path:no>/freeze', methods=['POST'])
def trace_demand_freeze(no):
    _ready()
    if session.get('user_role') not in ('platform_admin', 'admin'):
        abort(403)
    try:
        prior, _row = trace_mod.get_frozen('demand', no=no)
        if prior and prior.get('source') in ('release', 'post'):
            flash('该需求已随版本发布归档，不能用手工归档覆盖发布快照。', 'error')
        else:
            info = trace_mod.freeze_demand(no, actor=_op(), source='manual')
            flash('需求履历已归档：%s' % info['trace_no'], 'ok')
    except Exception as e:
        flash('归档失败：%s' % e, 'error')
    return redirect(url_for('file_center.trace_demand', no=no))


@blueprint.route('/bundles')
def bundles():
    _ready()
    con = _db()
    try:
        rows = _rows(con, 'SELECT * FROM fc_bundles ORDER BY id DESC')
    finally:
        con.close()
    return render_template('fc_bundles.html', rows=rows)


@blueprint.route('/bundles/<int:bid>')
def bundle_detail(bid):
    b = bundle_mod.get_bundle(bid)
    if not b:
        abort(404)
    items = bundle_mod.bundle_files(bid)
    missing = json_load(b.get('missing_json'), [])
    return render_template('fc_bundle.html', b=b, items=items, missing=missing)


@blueprint.route('/bundles/<int:bid>/download')
def bundle_download(bid):
    b = bundle_mod.get_bundle(bid)
    if not b or not b.get('zip_path'):
        abort(404)
    event(bundle_id=bid, event_type='download', actor=_op(), detail={'target': 'zip'})
    log_operation('资料中心', '下载资料包', b.get('bundle_no') or str(bid), _op())
    return _send_local(b['zip_path'], os.path.basename(b['zip_path']))


@blueprint.route('/bundles/<int:bid>/report')
def bundle_report(bid):
    b = bundle_mod.get_bundle(bid)
    if not b or not b.get('report_html_path'):
        abort(404)
    return _send_local(b['report_html_path'], '版本测试报告.html', inline=True)


@blueprint.route('/bundles/<int:bid>/report.docx')
def bundle_report_docx(bid):
    b = bundle_mod.get_bundle(bid)
    if not b or not b.get('report_docx_path'):
        abort(404)
    return _send_local(b['report_docx_path'], '版本测试报告.docx')


@blueprint.route('/bundles/<int:bid>/notes')
def bundle_notes(bid):
    b = bundle_mod.get_bundle(bid)
    if not b or not b.get('notes_html_path'):
        abort(404)
    return _send_local(b['notes_html_path'], '版本说明.html', inline=True)


@blueprint.route('/bundles/<int:bid>/notes.docx')
def bundle_notes_docx(bid):
    b = bundle_mod.get_bundle(bid)
    if not b or not b.get('notes_docx_path'):
        abort(404)
    return _send_local(b['notes_docx_path'], '版本说明.docx')


@blueprint.route('/generate', methods=['POST'])
def generate():
    product = (request.form.get('product') or '').strip()
    version = (request.form.get('version') or '').strip()
    phase = (request.form.get('phase') or 'review').strip()
    if phase not in ('review', 'final'):
        phase = 'review'
    force = (request.form.get('force') or '') == '1'
    try:
        known = {(v.get('product_code'), v.get('version_no')) for v in bundle_mod.version_list()}
        if (product, version) not in known:
            flash('未找到该产品与版本，未生成资料包。', 'error')
            return redirect(url_for('file_center.versions'))
        scan_all()
        row = bundle_mod.ensure_bundle(product, version, phase, _op(), force=force)
        flash('已生成资料包：%s' % row.get('bundle_no'), 'ok')
        return redirect(url_for('file_center.bundle_detail', bid=row['id']))
    except Exception as e:
        flash('生成失败：%s' % e, 'error')
        return redirect(url_for('file_center.versions', product=product))


@blueprint.route('/sync', methods=['POST'])
def sync():
    try:
        n, missing, errors = scan_all()
        made = bundle_mod.auto_pending()
        msg = '同步完成：索引 %s 项，缺失 %s 项' % (n, missing)
        if errors:
            msg += '；%s 个数据源异常' % len(errors)
        if made:
            msg += '；自动生成 %s 个资料包' % len(made)
        flash(msg, 'ok' if not errors else 'warn')
    except Exception as e:
        flash('同步失败：%s' % e, 'error')
    return redirect(request.referrer or url_for('file_center.index'))


@blueprint.route('/health')
def health_page():
    _ready()
    return render_template('fc_health.html', h=health())


@blueprint.route('/audit')
def audit():
    if session.get('user_role') not in ('platform_admin', 'admin'):
        flash('审计与完整性核验仅系统管理员可查看', 'error')
        return redirect(url_for('file_center.index'))
    _ready()
    return render_template('fc_audit.html', a=integrity_mod.summary(), active='audit')


@blueprint.route('/audit/run', methods=['POST'])
def audit_run():
    if session.get('user_role') not in ('platform_admin', 'admin'):
        flash('只有系统管理员可以执行完整性核验', 'error')
        return redirect(url_for('file_center.audit'))
    limit = request.form.get('limit') or 2000
    try:
        limit = max(1, min(int(limit), 20000))
    except ValueError:
        limit = 2000
    try:
        stats = integrity_mod.run_integrity(limit=limit, actor=session.get('username') or 'admin')
        flash('核验完成：文件 %(file)s、资料包 %(bundle)s、履历 %(trace)s；通过 %(ok)s，缺失 %(missing)s，不一致 %(mismatch)s。' % stats,
              'ok' if not (stats.get('missing') or stats.get('mismatch') or stats.get('error')) else 'warn')
    except Exception as e:
        flash('完整性核验失败：%s' % e, 'error')
    return redirect(url_for('file_center.audit'))


# --------------------------------------------------------------------------
# OpenAPI v1（本插件自己的库）
# --------------------------------------------------------------------------
OPENAPI_TABLES = [
    ('fc_files', '全平台资料索引', ['id', 'sha256', 'size', 'ext', 'original_name',
                                     'source_plugin', 'source_type', 'source_id', 'source_url', 'page_url', 'category',
                                     'title', 'business_no', 'product_code', 'version_no', 'owner', 'participants',
                                     'uploader', 'source_time', 'first_seen', 'last_seen', 'status', 'context_json',
                                     'note']),
    ('fc_bundles', '版本资料包', ['id', 'bundle_key', 'bundle_no', 'product_code', 'version_no', 'phase', 'status',
                                  'review_status', 'review_submitted_by', 'review_submitted_at', 'released_at',
                                  'sha256', 'size', 'missing_json', 'generated_at', 'frozen_at']),
    ('fc_events', '资料事件', ['id', 'file_id', 'bundle_id', 'event_type', 'actor', 'at']),
    ('fc_traces', '版本/需求履历快照', ['id', 'trace_no', 'kind', 'product_code', 'version_no', 'demand_no',
                                        'source', 'html_path', 'sha256', 'generated_at', 'frozen_at', 'created_by']),
]


@blueprint.route('/__openapi/datasets')
def openapi_datasets():
    _ready()
    con = _db()
    try:
        tables = []
        for logical, label, fields in OPENAPI_TABLES:
            cnt = con.execute('SELECT COUNT(*) FROM %s' % logical).fetchone()[0]
            tables.append({'name': logical, 'label': label, 'fields': fields, 'count': cnt})
        return jsonify({'openapi': 'v1', 'plugin': 'file_center', 'tables': tables})
    finally:
        con.close()


@blueprint.route('/__openapi/rows')
def openapi_rows():
    logical = (request.args.get('table') or '').strip()
    allowed = {x[0]: x[2] for x in OPENAPI_TABLES}
    if logical not in allowed:
        return jsonify({'error': 'unknown table', 'tables': list(allowed)}), 400
    try:
        limit = min(max(int(request.args.get('limit') or 200), 1), 1000)
        offset = max(int(request.args.get('offset') or 0), 0)
    except (TypeError, ValueError):
        limit, offset = 200, 0
    _ready()
    con = _db()
    try:
        total = con.execute('SELECT COUNT(*) FROM %s' % logical).fetchone()[0]
        rows = con.execute('SELECT * FROM %s ORDER BY id LIMIT ? OFFSET ?' % logical, (limit, offset)).fetchall()
        keep = [f for f in allowed[logical] if f in rows[0].keys()] if rows else allowed[logical]
        out_rows = []
        for r in rows:
            row = {k: r[k] for k in keep}
            if logical == 'fc_files' and row.get('source_plugin') == 'file_system':
                row['source_id'] = ''
                row['context_json'] = json.dumps(
                    _public_context('file_system', json_load(r['context_json'], {})),
                    ensure_ascii=False)
            out_rows.append(row)
        return jsonify({'table': logical, 'fields': keep, 'rows': out_rows,
                        'total': total, 'limit': limit, 'offset': offset})
    finally:
        con.close()
