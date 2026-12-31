# -*- coding: utf-8 -*-
"""部门测试 · 测试管理（原生平台插件）

替换 v17 的演示壳：完整承接「转测任务 → 迭代版本 → 需求池/测试点/用例库 → 执行结果 →
缺陷 → 报告 → 分析」全链路，并继续向 dt_batches/dt_items 投影，保证需求工单与版本规划门禁不受影响。
"""
from plugins import listkit
import io
import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
import zipfile
from datetime import datetime
from urllib.parse import quote

import perms
from flask import (abort, current_app, flash, get_flashed_messages, jsonify, redirect,
                   render_template, request, send_file, send_from_directory, session, url_for)

from plugin_system import get_plugin_db
from plugins.dept_testing import qt_charts as charts
from plugins.dept_testing import qt_db as D
from plugins.dept_testing import qt_docx as DOCX
# v17.8.3.0 启动加速：openpyxl 冷启动会连带加载大量工作表/图表模块，
# 部门测试普通页面并不需要 Excel；改成真正导入/导出/解析报告时再加载。
def _excel():
    from plugins.dept_testing import qt_excel
    return qt_excel
from plugins.base import make_blueprint

blueprint = make_blueprint('dept_testing', __name__, url_prefix='/dept_testing')


@blueprint.app_template_filter('st_label')
def _status_label_filter(value):
    """缺陷状态统一显示口径（v17.9.43.0）：内部码 '已解决' 一律显示“待验证”。"""
    return D.status_label(value)


PID = 'dept_testing'

def _as_int(value, default=0):
    """表单/查询里的数字参数坏值不抛 500，统一按默认值进入业务校验。"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return default



ARTIFACT_CATEGORIES = ['发布版本包', '测试报告', '测试原始数据', '发布说明', '日志与截图', '其他']
FEEDBACK_CATEGORIES = ['使用问题', '优化建议', '数据错误', '其他']
FEEDBACK_STATUS = ['待处理', '已处理']
MAX_ARTIFACT_SIZE = 200 * 1024 * 1024

# 与经典版保持一致的受控词典。任务页、公共资产库、编辑页、筛选器统一从这里取，
# 避免同一个业务字段在不同页面出现不同叫法或自由文本。
REQ_PRIORITIES = ['高', '中', '低']
REQ_TYPES = ['功能', '性能']
REQ_SOURCES = ['新增设计', '回归缺陷', '基线功能']
REQ_SYSTEM_TYPES = ['移动通信', '物联网']
REQ_MODULES = ['协议栈', '物理层', '平台']
DESIGN_METHODS = D.DESIGN_METHOD_DEFAULTS
CASE_TYPES = D.CASE_TYPE_DEFAULTS
TEST_ENVS = D.TEST_ENV_DEFAULTS


@blueprint.before_request
def _boot():
    D.ensure()
    if request.method == 'POST':
        # 任何写操作都让首页/任务列表的短缓存失效，避免数字滞后。
        D.clear_short_cache()




def _defect_version_options():
    """缺陷“解决版本”候选（实现在 qt_db，供列表/详情共用）。"""
    from plugins.dept_testing import qt_db as _D
    _D.ensure()
    return _D.defect_version_options()

try:
    from status_rules import defect_badge as _defect_badge_fn
    from status_rules import defect_label as _defect_label_fn
    from status_rules import release_gate as _release_gate_fn
    from status_rules import round_gate as _round_gate_fn
except ImportError:  # 兼容以包方式启动
    from app.status_rules import defect_badge as _defect_badge_fn
    from app.status_rules import defect_label as _defect_label_fn
    from app.status_rules import release_gate as _release_gate_fn
    from app.status_rules import round_gate as _round_gate_fn


def _ctx(**kw):
    ctx = {
        'qt_role': D.role(),
        'qt_me': D.my_name(),
        'qt_username': D.me(),
        'qt_admin': D.is_admin(),
        'qt_platform_admin': D.is_platform_admin(),
        'qt_can_edit': D.role() in ('admin', 'user'),
        'qt_can_register_defect': D.can_register_defect(),
        # v17.9.40.0：缺陷“解决版本”给候选，避免手打错版本号
        'defect_versions': _defect_version_options(),
        'can_create_task_any': _can_create_any_task(),
        'today': D.today(),
        # v17.11.4.0：缺陷状态徽章/文案统一由 status_rules 给，模板不再各自拼
        'defect_badge': _defect_badge_fn,
        'defect_label': _defect_label_fn,
        # v17.11.4.0：收尾/发布门禁只有一套判据，模板里不再各写 if
        'round_gate': _round_gate_fn,
        'release_gate': _release_gate_fn,
        'req_priorities': REQ_PRIORITIES,
        'req_types': REQ_TYPES,
        'req_sources': REQ_SOURCES,
        'req_system_types': REQ_SYSTEM_TYPES,
        'req_modules': REQ_MODULES,
        'design_methods': DESIGN_METHODS,
        'case_types': CASE_TYPES,
        'test_envs': TEST_ENVS,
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


def _next_url(default):
    """仅接受站内绝对路径，防止开放重定向。"""
    nxt = (request.form.get('next') or request.args.get('next') or '').strip()
    if nxt.startswith('/') and not nxt.startswith('//'):
        return redirect(nxt)
    return redirect(default)


def _lean_task_url(cid, rid=0, tab='transfer'):
    return url_for('dept_testing.task_detail', cid=cid, tab=tab, rid=rid or None)


def _task_req_ids(cid):
    return set(D.task_requirement_ids(cid))


def _task_point_ids(cid):
    return {x['id'] for x in D.task_points(cid)}


def _task_case_ids(cid):
    return set(D.task_case_ids(cid))


def _round_version_exists(cid, version_no, exclude_rid=0):
    if not version_no:
        return False
    row = D.one('SELECT id FROM %s WHERE campaign_id=? AND version_no=? AND id!=?'
                % D.t('qt_rounds'), (cid, version_no, exclude_rid or 0))
    return bool(row)


def _option_value(raw, allowed, default=''):
    """受控字段落库前统一清洗；历史自由文本仍允许保存，但新页面只提供固定选项。"""
    value = (raw or '').strip()
    if value and allowed and value not in allowed:
        # 兼容旧数据/外部系统传入的自由文本，不强行清空，避免编辑旧记录时丢字段。
        return value
    return value or default


def _missing_req_field(f):
    for key, label in (('source', '需求类别'), ('req_type', '需求类型'),
                       ('system_type', '体制类型'), ('module', '所属模块')):
        if not (f.get(key) or '').strip():
            return label
    return ''


ORDER_DOMAINS = ['协议栈', '物理层', '平台']
ORDER_UNGROUPED = '未分领域'
ORDER_BLOCKS = [
    ('new', '新增设计', 'new_features'),
    ('regression', '回归缺陷', 'regression_defects'),
    ('basic', '基线功能', 'basic_features'),
    ('focus', '重点关注', 'focus_points'),
]
ORDER_DOMAIN_KEYS = {'协议栈': 'protocol', '物理层': 'physical', '平台': 'platform', ORDER_UNGROUPED: 'ungrouped'}


def _empty_order_sections():
    return {name: {d: [] for d in ORDER_DOMAINS + [ORDER_UNGROUPED]} for _, _, name in ORDER_BLOCKS}


def _parse_order_text(text):
    sections = {d: [] for d in ORDER_DOMAINS + [ORDER_UNGROUPED]}
    current = ORDER_UNGROUPED
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line:
            continue
        m = re.match(r'^【\s*(.+?)\s*】$', line)
        if m and m.group(1) in sections:
            current = m.group(1)
            continue
        line = re.sub(r'^\s*(?:\d+\s*[.、)]|[-*•])\s*', '', line).strip()
        if line:
            sections[current].append(line)
    return sections


def _load_order_sections(order):
    raw = order.get('sections_json') or ''
    data = D.jloads(raw, {})
    out = _empty_order_sections()
    for _, _, field in ORDER_BLOCKS:
        src = data.get(field) if isinstance(data, dict) else None
        if isinstance(src, dict):
            for d in ORDER_DOMAINS + [ORDER_UNGROUPED]:
                out[field][d] = [str(x).strip() for x in (src.get(d) or []) if str(x).strip()]
        else:
            out[field] = _parse_order_text(order.get(field) or '')
    return out


def _serialize_order_sections(sections):
    parts = []
    for d in ORDER_DOMAINS + [ORDER_UNGROUPED]:
        items = [str(x).strip() for x in (sections.get(d) or []) if str(x).strip()]
        if not items:
            continue
        if d != ORDER_UNGROUPED or parts:
            parts.append('【%s】' % d)
        for i, item in enumerate(items, 1):
            parts.append('%d. %s' % (i, item))
    return '\n'.join(parts)


def _read_order_sections_from_form(prefix):
    sections = {d: [] for d in ORDER_DOMAINS + [ORDER_UNGROUPED]}
    for d, key in ORDER_DOMAIN_KEYS.items():
        sections[d] = [x.strip() for x in request.form.getlist('%s_%s' % (prefix, key)) if x.strip()]
    return sections


def _append_unique(items, text):
    text = (text or '').strip()
    if text and text not in items:
        items.append(text)


def _group_requirements(reqs):
    order = {x: i for i, x in enumerate(ORDER_DOMAINS)}
    groups = {}
    for r in reqs:
        module = (r.get('module') or '').strip() or '未分模块'
        groups.setdefault(module, []).append(r)
    def rank(name):
        if name in order:
            return order[name]
        if name == '未分模块':
            return len(ORDER_DOMAINS) + 1
        return len(ORDER_DOMAINS)
    return [{'module': k, 'reqs': groups[k]} for k in sorted(groups, key=lambda x: (rank(x), x))]


def _order_selected_reqs(order, key):
    ids = []
    for x in D.jloads(order.get(key), []):
        try:
            ids.append(int(x))
        except Exception:
            pass
    if not ids:
        return []
    marks = ','.join('?' * len(ids))
    return D.q('SELECT * FROM %s WHERE id IN (%s) AND deleted_at IS NULL ORDER BY code, id'
               % (D.t('qt_requirements'), marks), tuple(ids))


def _order_selected_defects(order, cid):
    ids = []
    for x in D.jloads(order.get('regression_defect_nos'), []):
        m = re.match(r'^BUG-(\d+)$', str(x or '').strip(), re.I)
        if m:
            ids.append(int(m.group(1)))
    if not ids or not cid:
        return []
    marks = ','.join('?' * len(ids))
    return D.q('SELECT * FROM %s WHERE campaign_id=? AND id IN (%s) ORDER BY id'
               % (D.t('qt_defects'), marks), (cid,) + tuple(ids))


def _order_block_display(order, cid, field, req_key=None):
    """转测单导出/报告口径：已选需求或缺陷 + 分域说明，两者分开展示。"""
    lines = []
    selected = _order_selected_reqs(order, req_key) if req_key else []
    if selected:
        lines.append('已选需求：' + '；'.join('%s %s' % (r.get('code') or '', r.get('title') or '') for r in selected))
    if field == 'regression_defects':
        defects = _order_selected_defects(order, cid)
        if defects:
            lines.append('已选缺陷：' + '；'.join('%s %s' % (D.defect_no(d), (d.get('description') or '')[:80]) for d in defects))
    sections = _load_order_sections(order)
    for domain in ORDER_DOMAINS + [ORDER_UNGROUPED]:
        for item in sections.get(field, {}).get(domain, []):
            lines.append('%s：%s' % (domain, item))
    return '\n'.join(lines) or '无'


def _sync_campaign(cid):
    for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)):
        D.sync_round(r['id'])


def _deny(msg='只有任务创建人、任务负责人或测试管理员可以修改'):
    if request.headers.get('X-BOS-AJAX') == '1' or request.form.get('ajax') == '1':
        return jsonify(ok=False, msg=msg, level='error')
    flash(msg, 'error')
    return redirect(request.referrer or url_for('dept_testing.index'))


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


def _version_options(product_code=''):
    """新建任务页可选的版本。显示全部状态，门禁由预览区说明。"""
    try:
        con = get_plugin_db('version_plan')
        sql = ('SELECT version_no, product_code, status, test_date, release_date FROM version_plan_versions '
               'WHERE COALESCE(product_code,"")!="" AND status NOT IN ("已发布","已归档")')
        args = []
        if (product_code or '').strip():
            sql += ' AND product_code=?'
            args.append(product_code.strip())
        sql += ' ORDER BY id DESC'
        return [dict(x) for x in con.execute(sql, tuple(args)).fetchall()]
    except Exception:
        return []


def _parse_extra_items(raw):
    out = []
    for line in (raw or '').splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [x.strip() for x in line.split('|')]
        while len(parts) < 3:
            parts.append('')
        out.append({'section': parts[0], 'item': parts[1], 'note': parts[2]})
    return out


def _task_recipient_owner(product_code, fallback=''):
    try:
        con = get_plugin_db('version_plan')
        row = con.execute('SELECT owner FROM version_plan_products WHERE code=?', (product_code or '',)).fetchone()
        return (row['owner'] if row else '') or fallback
    except Exception:
        return fallback


def _display_user(value, users=None):
    """把账号/姓名统一成人员显示名；找不到就原样返回，避免凭空造人。"""
    raw = (value or '').strip()
    if not raw:
        return ''
    users = users if users is not None else _platform_users()
    for u in users:
        names = ((u.get('username') or ''), (u.get('display_name') or ''))
        if raw in names:
            return (u.get('display_name') or u.get('username') or raw).strip()
    return raw


def _is_admin_identity(value, users=None):
    # v17.11.2.0：人名/身份判权收敛到 app/perms.py
    return perms.is_admin_identity(value, users)


def _wbs_test_owner(snap, users=None):
    """从版本 WBS 任务的参与人里找测试侧（用户名带 qa 或部门含测试）。

    比“上一轮任务 owner”可靠：回归/演示数据里上一轮任务可能是 admin 代建，
    不能把系统管理员默认成接测人。
    """
    users = users if users is not None else _platform_users()
    candidates = []
    for t in ((snap or {}).get('wbs', {}) or {}).get('all_tasks', []) or []:
        for raw in re.split(r'[,，、;；\s]+', str(t.get('collaborators') or '')):
            raw = raw.strip()
            if raw:
                candidates.append(raw)
    for raw in candidates:
        for u in users:
            if raw in ((u.get('username') or ''), (u.get('display_name') or '')):
                username = (u.get('username') or '').lower()
                dept = (u.get('department') or '')
                if 'qa' in username or 'test' in username or '测试' in dept or '质量' in dept:
                    return (u.get('display_name') or u.get('username') or '').strip()
    return ''


def _product_owner(product_code, users=None):
    try:
        con = get_plugin_db('version_plan')
        row = con.execute('SELECT code, name, owner FROM version_plan_products WHERE code=?',
                          (product_code or '',)).fetchone()
        return dict(row) if row else {}
    except Exception:
        return {}


def _last_task_prefill(product_code, users=None):
    """同产品上一轮转测的接测人/测试负责人，作为新版本默认值；不跨产品借人。"""
    out = {}
    try:
        camp = D.one('SELECT * FROM %s WHERE COALESCE(product_code,"")=? AND COALESCE(archived_at,"")="" '
                     'ORDER BY id DESC LIMIT 1' % D.t('qt_campaigns'), (product_code or '',))
        if camp:
            if not _is_admin_identity(camp.get('owner'), users):
                out['owner'] = _display_user(camp.get('owner'), users)
            tr = D.one('SELECT * FROM %s WHERE campaign_id=? ORDER BY id DESC LIMIT 1'
                       % D.t('qt_transfers'), (int(camp['id']),))
            if tr:
                if not _is_admin_identity(tr.get('test_manager'), users):
                    out['test_manager'] = _display_user(tr.get('test_manager'), users)
                if not _is_admin_identity(tr.get('product_manager'), users):
                    out['product_manager'] = _display_user(tr.get('product_manager'), users)
                out['focus_points'] = (tr.get('focus_points') or '').strip()
                out['basic_features'] = (tr.get('basic_features') or '').strip()
    except Exception:
        return out
    return out


def _version_task_prefill(product_code, version_no, snap=None):
    """新建页从版本规划自动带出的默认值。

    v17.8.20：此前 task_new 固定传 transfer={}，产品负责人/测试负责人/版本编号/
    测试周期一律空着，用户选完版本仍要手抄一遍。这里只做“可靠字段”的带出：
    版本元数据缺失的下载地址、软件包文件不猜，保持为空并提示人工填写。
    """
    users = _platform_users()
    meta = (snap or {}).get('version_meta') or {}
    if not meta:
        try:
            con = get_plugin_db('version_plan')
            row = con.execute('SELECT * FROM version_plan_versions WHERE version_no=? AND COALESCE(product_code,"")=?',
                              (version_no or '', product_code or '')).fetchone()
            meta = dict(row) if row else {}
        except Exception:
            meta = {}
    prev = _last_task_prefill(product_code, users)
    product = _product_owner(product_code, users)
    product_manager = _display_user(product.get('owner'), users) or prev.get('product_manager', '')
    # v17.8.20：当前版本 WBS 里明确挂的测试协作人优先；没有才沿用同产品上一轮，
    # 避免版本换了、接测人还停在上一版。
    test_manager = (_wbs_test_owner(snap, users) or prev.get('test_manager', '')
                    or prev.get('owner', ''))
    if _is_admin_identity(test_manager, users):
        test_manager = _wbs_test_owner(snap, users)
    owner = test_manager or prev.get('owner', '')
    code = (version_no or '').strip()
    if code and not re.match(r'^[A-Za-z0-9._/\- ]{1,64}$', code):
        code = ''
    if code:
        try:
            if D.swcode_owner(code, 0):
                code = ''
        except Exception:
            pass
    # 任务说明已经写模块、目标客户和升级方式；重点关注只留“测试风险点”，
    # 避免新建页两段文字几乎一样，用户不知道区别。
    focus_parts = []
    for label, key in (('接口变更', 'interface_change'), ('已知问题', 'known_issues')):
        val = (meta.get(key) or '').strip()
        if val and val not in ('无', '暂无', '-'):
            focus_parts.append('%s：%s' % (label, val))
    description_parts = []
    if (meta.get('modules') or '').strip():
        description_parts.append('模块：%s' % meta['modules'].strip())
    if (meta.get('target_customers') or '').strip():
        description_parts.append('目标客户：%s' % meta['target_customers'].strip())
    if (meta.get('upgrade_path') or '').strip():
        description_parts.append('升级方式：%s' % meta['upgrade_path'].strip())
    return {
        'software_version_code': code,
        'product_manager': product_manager,
        'test_manager': test_manager,
        'owner': owner,
        'test_start_date': (meta.get('test_date') or '').strip(),
        'test_end_date': (meta.get('release_date') or '').strip(),
        'plan_release_date': (meta.get('release_date') or '').strip(),
        'description': '；'.join(description_parts),
        'focus_points': '；'.join(focus_parts) or prev.get('focus_points', ''),
        'basic_features': (meta.get('regression_scope') or '').strip() or prev.get('basic_features', ''),
        'download_url': '',
    }


def _can_prepare_task(c):
    """准备阶段（建单后、接测前）：产品负责人、任务负责人、测试管理员都能维护转测材料。"""
    if not c or c.get('status') == 'archived':
        return False
    return bool(D.can_edit(c) or _is_product_owner_code(c.get('product_code')))


def _is_product_owner_code(product_code):
    """产品负责人才能发起该产品的测试任务；管理员兜底。"""
    if D.is_admin():
        return True
    try:
        con = get_plugin_db('version_plan')
        row = con.execute('SELECT owner FROM version_plan_products WHERE code=?', (product_code or '',)).fetchone()
        owner = (row['owner'] if row else '').strip()
        return owner in (D.me(), D.my_name())
    except Exception:
        return False


def _can_create_any_task():
    """新建测试任务是公开业务：所有非访客账号都能发起，任务建好后按负责人/创建人收口。"""
    return D.role() in ('admin', 'user')


def _save_bundle_files(cid, rid, bundle, files, note=''):
    """把新建任务时选择的被测文件写入当前有效转测包。"""
    if not bundle or not files:
        return 0, 0
    folder = os.path.join(_artifact_root(), str(cid), str(rid))
    os.makedirs(folder, exist_ok=True)
    saved, skipped = 0, 0
    for fs in files:
        if not fs or not fs.filename:
            continue
        if _size(fs) > MAX_ARTIFACT_SIZE:
            skipped += 1
            continue
        stored = _artifact_stored_name(cid, fs.filename)
        path = os.path.join(folder, stored)
        fs.save(path)
        _register_artifact(cid, rid, bundle, path, fs.filename, stored, note)
        saved += 1
    return saved, skipped


def _artifact_stored_name(cid, filename):
    seq = D.scalar('SELECT COUNT(*) FROM %s WHERE campaign_id=?' % D.t('qt_artifacts'), (cid,)) + 1
    ext = os.path.splitext(filename or '')[1][:16]
    return '%s_%s_%s%s' % (datetime.now().strftime('%Y%m%d%H%M%S'), seq, uuid.uuid4().hex[:6], ext)


def _register_artifact(cid, rid, bundle, path, filename, stored, note=''):
    """把一个已经落盘的文件登记成转测包产物（直接上传与暂存上传共用一套登记）。"""
    sha = _sha256_path(path)
    _dedupe_artifact_file(path, sha)
    has_primary = D.scalar('SELECT COUNT(*) FROM %s WHERE bundle_id=? AND is_primary=1'
                           % D.t('qt_artifacts'), (bundle['id'],))
    is_primary = 0 if has_primary else 1
    role = '主包' if is_primary else '配套文件'
    aid = D.run('INSERT INTO %s(campaign_id, round_id, bundle_id, category, title, file_name, stored_name, '
                'size, sha256, is_primary, file_role, note, uploaded_by, uploaded_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_artifacts'),
                (cid, rid, bundle['id'], '发布版本包', filename, filename, stored,
                 os.path.getsize(path), sha, is_primary, role, note, D.my_name(), D.now()))
    if is_primary:
        D.run('UPDATE %s SET primary_artifact_id=? WHERE id=?' % D.t('qt_transfer_bundles'),
              (aid, bundle['id']))
    _bind_transfer_bundle(rid, bundle['id'])
    return aid


# ---------------- 新建任务页：被测文件先暂存（v17.11.6.0） ----------------
# 新建时还没有任务/迭代编号，附件没有落点，所以原来只有一个裸 file input：
# 选完不知道有没有选上、传错了也删不掉。现在先按草稿号暂存到 uploads/staging/<草稿号>/，
# 就地显示“已上传 xxMB ✓ / 删除”，提交建任务时再搬到正式转测包；未提交的草稿 24 小时清掉。
STAGE_TTL_SECONDS = 24 * 3600


def _stage_root():
    return os.path.join(os.path.dirname(_upload_root()), 'staging')


def _stage_token():
    tok = (session.get('qt_new_stage') or '').strip()
    if not re.match(r'^[0-9a-f]{32}$', tok):
        tok = uuid.uuid4().hex
        session['qt_new_stage'] = tok
    return tok


def _stage_dir(token=None):
    return os.path.join(_stage_root(), token or _stage_token())


def _stage_files():
    folder = _stage_dir()
    out = []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return out
    for name in names:
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        out.append({'name': name, 'size': st.st_size, 'size_text': _human_size(st.st_size)})
    return out


def _human_size(n):
    n = float(n or 0)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return ('%.0f%s' if unit == 'B' else '%.1f%s') % (n, unit)
        n /= 1024.0
    return '%.1fGB' % n


def _safe_stage_name(name):
    base = os.path.basename((name or '').replace('\\', '/')).strip()
    base = re.sub(r'[\x00-\x1f]', '', base) or 'artifact.bin'
    return base[:180]


def _stage_purge():
    """清掉 24 小时没人提交的草稿文件，避免 uploads 目录只涨不消。"""
    root = _stage_root()
    try:
        names = os.listdir(root)
    except OSError:
        return
    now = datetime.now().timestamp()
    for name in names:
        folder = os.path.join(root, name)
        if not os.path.isdir(folder):
            continue
        try:
            if now - os.path.getmtime(folder) < STAGE_TTL_SECONDS:
                continue
            shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


def _stage_clear():
    shutil.rmtree(_stage_dir(), ignore_errors=True)


def _stage_saved_count(token, name):
    """同名文件重复上传时自动加序号，避免互相覆盖。"""
    base, ext = os.path.splitext(name)
    cand, i = name, 2
    while os.path.exists(os.path.join(_stage_dir(token), cand)):
        cand = '%s(%d)%s' % (base, i, ext)
        i += 1
    return cand


def _stage_fragment():
    return render_template('_new_stage_files.html', staged_files=_stage_files())


def _save_staged_files(cid, rid, bundle, names, note=''):
    """把新建页暂存的文件搬进正式转测包。"""
    if not bundle or not names:
        return 0, 0
    folder = os.path.join(_artifact_root(), str(cid), str(rid))
    os.makedirs(folder, exist_ok=True)
    src_dir = _stage_dir()
    saved, skipped = 0, 0
    for name in names:
        src = os.path.join(src_dir, name)
        if not os.path.isfile(src) or os.path.getsize(src) > MAX_ARTIFACT_SIZE:
            skipped += 1
            continue
        stored = _artifact_stored_name(cid, name)
        dst = os.path.join(folder, stored)
        try:
            shutil.move(src, dst)
        except Exception:
            skipped += 1
            continue
        _register_artifact(cid, rid, bundle, dst, name, stored, note)
        saved += 1
    return saved, skipped


@blueprint.route('/tasks/new/staging', methods=['POST'])
def task_new_stage_upload():
    """新建任务页先上传：落暂存目录，回包只换“已上传文件”这一块。"""
    if D.role() not in ('admin', 'user'):
        return _deny('当前账号是访客，不能上传被测文件')
    _stage_purge()
    files = [f for f in (request.files.getlist('files') + request.files.getlist('file')) if f and f.filename]
    if not files:
        if _wants_ajax():
            return jsonify(ok=False, msg='请先选择要上传的文件', level='error', html=_stage_fragment())
        flash('请先选择要上传的文件', 'error')
        return redirect(url_for('dept_testing.task_new'))
    token = _stage_token()
    folder = _stage_dir(token)
    os.makedirs(folder, exist_ok=True)
    saved, big = [], []
    for fs in files:
        name = _safe_stage_name(fs.filename)
        if _size(fs) > MAX_ARTIFACT_SIZE:
            big.append(name)
            continue
        target = os.path.join(folder, _stage_saved_count(token, name))
        fs.save(target)
        saved.append(os.path.basename(target))
    msgs = []
    if saved:
        msgs.append('已上传 %d 个文件：%s' % (len(saved), '、'.join(saved)))
        msgs.append('点「提交并创建任务」时才会归入转测包；未提交的草稿 24 小时后自动清理。')
    if big:
        msgs.append('%d 个文件超过 200MB 已跳过：%s' % (len(big), '、'.join(big)))
    msg = '；'.join(msgs) or '没有文件被保存'
    level = 'success' if saved else 'error'
    if _wants_ajax():
        return jsonify(ok=bool(saved), msg=msg, level=level, html=_stage_fragment())
    flash(msg, level)
    return redirect(url_for('dept_testing.task_new'))


@blueprint.route('/tasks/new/staging/delete', methods=['POST'])
def task_new_stage_delete():
    """删掉暂存里选错的文件（只删本浏览器草稿目录里的这一个文件）。"""
    if D.role() not in ('admin', 'user'):
        return _deny('当前账号是访客，不能删除文件')
    name = _safe_stage_name(request.form.get('name') or '')
    path = os.path.join(_stage_dir(), name)
    removed = False
    if name and os.path.isfile(path):
        try:
            os.remove(path)
            removed = True
        except OSError:
            removed = False
    msg = ('已删除暂存文件：%s' % name) if removed else ('文件不存在或已删除：%s' % (name or '-'))
    if _wants_ajax():
        return jsonify(ok=removed, msg=msg, level='success' if removed else 'error', html=_stage_fragment())
    flash(msg, 'success' if removed else 'error')
    return redirect(url_for('dept_testing.task_new'))


def _task_gate(preview, product, version):
    """新建测试任务页顶部的即时门禁提示。

    选完产品/版本后，GET 预览已经拿到 version_snapshot；这里把“为什么不能建、下一步去哪”
    变成一条红色门禁条和可点击动作，不再等用户填完整张表单、提交后才报错。
    """
    if not preview or not product or not version:
        return None
    snap = preview.get('snap') or {}
    existing = preview.get('existing')
    if existing:
        return {
            'ready': False, 'title': '该版本已有测试任务',
            'detail': '不要重复创建；直接进入已有任务，或在任务内新建补测迭代。',
            'action_label': '打开已有任务', 'action_url': url_for('dept_testing.task_detail', cid=existing['id']),
        }
    if snap.get('transfer_ready'):
        return {'ready': True, 'title': '转测门禁已满足',
                'detail': '创建后仍需研发侧确认和测试侧接测，不会自动开始执行。',
                'action_label': '', 'action_url': ''}
    owner = _display_user((_product_owner(product) or {}).get('owner') or '') or '产品负责人'
    blocker = snap.get('transfer_blocker') or '版本还不满足转测条件'
    no_wbs = bool(snap.get('no_wbs'))
    unfinished = bool(snap.get('unfinished'))
    if no_wbs:
        detail = blocker + '。先由产品负责人把本版需求展开到 WBS，再回来创建。'
        action_label, action_url = '去版本详情展开 WBS', url_for(
            'version_plan.version_detail', no=version, product=product, expand_wbs=1)
    elif unfinished:
        detail = blocker + '。先到 WBS 版本交付页完成剩余任务，再回来创建。'
        action_label, action_url = '去 WBS 完成任务', url_for(
            'wbs.version_delivery', version=version, product=product)
    elif (snap.get('version_status') or '') not in ('开发中', '测试中'):
        detail = (blocker + '。先由产品负责人 %s 在版本详情确认范围并展开 WBS；'
                  '如果已展开但状态未刷新，打开版本详情会自动对齐。') % owner
        action_label, action_url = '去版本详情查看', url_for(
            'version_plan.version_detail', no=version, product=product)
    else:
        detail = blocker + '。'
        action_label, action_url = '去版本详情查看', url_for(
            'version_plan.version_detail', no=version, product=product)
    return {'ready': False, 'title': '版本还没满足转测门禁', 'detail': detail,
            'action_label': action_label, 'action_url': action_url}


def _start_regression_round(camp, version, product):
    """已发布版本的回归：版本不能再转测，但必须在原测试任务里开一轮回归。"""
    cid = int(camp['id'])
    n = D.scalar('SELECT COUNT(*) FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)) + 1
    name = '%s-REG' % version
    existing = D.one('SELECT id FROM %s WHERE campaign_id=? AND version_no=?' % D.t('qt_rounds'),
                     (cid, name))
    if existing:
        return int(existing['id'])
    from datetime import date, timedelta
    start = date.today().isoformat()
    end = (date.today() + timedelta(days=3)).isoformat()
    rid = D.run('INSERT INTO %s(campaign_id, name, description, iteration_no, version_no, is_release, '
                'pure_regression, pure_regression_reason, start_date, end_date, status, created_by, created_at, updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_rounds'),
                (cid, name, '发布后回归：验证已发布版本在真实使用中的稳定性，重点覆盖上个版本遗留缺陷与基础功能。',
                 n, name, 0, 1, '版本发布后回归', start, end, '准备中', D.me(), D.now(), D.now()))
    # 回归范围：本版需求 + 产品基础回归用例；有历史缺陷的用例一并带上。
    for req in D.q('SELECT id FROM %s WHERE campaign_id=? AND deleted_at IS NULL' % D.t('qt_requirements'), (cid,)):
        D.run('INSERT OR IGNORE INTO %s(round_id, requirement_id, updated_at) VALUES (?,?,?)'
              % D.t('qt_iter_reqs'), (rid, req['id'], D.now()))
    case_ids = set()
    for case in D.q('SELECT id FROM %s WHERE deleted_at IS NULL AND requirement_id IN '
                    '(SELECT id FROM %s WHERE campaign_id=?)' % (D.t('qt_cases'), D.t('qt_requirements')), (cid,)):
        case_ids.add(int(case['id']))
    for case in D.q('SELECT id FROM %s WHERE COALESCE(product_code,"")=? AND case_kind="baseline" '
                    'AND COALESCE(status,"active")="active" AND deleted_at IS NULL'
                    % D.t('qt_cases'), (product or '',)):
        case_ids.add(int(case['id']))
    for case_id in sorted(case_ids):
        D.run('INSERT OR IGNORE INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
              % D.t('qt_iter_cases'), (rid, case_id, D.now()))
    if not D.one('SELECT id FROM %s WHERE round_id=?' % D.t('qt_transfers'), (rid,)):
        # 已发布版本的回归不是重新转测：沿用原发布轮已经完成的研发会签和测试接测，
        # 直接给回归轮一张“已接收”的转测单，否则回归会被新的双确认门禁卡在“待研发确认”。
        prev = D.one('SELECT * FROM %s WHERE confirm_status IN ("已接收","已完成") '
                     'ORDER BY id DESC LIMIT 1' % D.t('qt_transfers')) or {}
        prev_code = (prev.get('software_version_code') or version or '').strip()
        code = prev_code + '-REG'
        if len(code) > 64:
            code = code[:60] + '-REG'
        if D.one('SELECT 1 FROM %s WHERE software_version_code=?' % D.t('qt_transfers'), (code,)):
            code = code[:55] + '-' + uuid.uuid4().hex[:4].upper() + '-REG'
        D.run('INSERT INTO %s(round_id, software_version, software_version_code, hw_sn, download_url, '
              'product_manager, test_manager, bundle_id, new_features, new_feature_req_ids, '
              'regression_defects, regression_defect_nos, basic_features, basic_feature_req_ids, '
              'focus_points, sections_json, confirm_status, dev_confirm_by, dev_confirm_at, '
              'test_accept_by, test_accept_at, dev_approvers, updated_by, updated_at) '
              'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_transfers'),
              (rid, name, code, prev.get('hw_sn') or '', prev.get('download_url') or '',
               (prev.get('product_manager') or camp.get('owner') or '').strip(),
               (prev.get('test_manager') or camp.get('owner') or '').strip(),
               int(prev.get('bundle_id') or 0),
               '发布后回归：沿用原发布轮已确认的版本范围与基础回归用例，不新增需求。',
               '', prev.get('regression_defects') or '', prev.get('regression_defect_nos') or '',
               prev.get('basic_features') or '', prev.get('basic_feature_req_ids') or '',
               prev.get('focus_points') or '', '[]', '已接收',
               prev.get('dev_confirm_by') or '', prev.get('dev_confirm_at') or '',
               prev.get('test_accept_by') or '', prev.get('test_accept_at') or '',
               prev.get('dev_approvers') or '', D.my_name(), D.now()))
        try:
            from .qt_lean import _scope_snapshot
            snap = _scope_snapshot(rid)
            D.run('UPDATE %s SET scope_snapshot=? WHERE round_id=?' % D.t('qt_transfers'), (snap, rid))
        except Exception:
            pass
    D.sync_round(rid)
    return rid

@blueprint.route('/tasks/new', methods=['GET', 'POST'])
def task_new():
    """部门测试管理内的唯一新建入口：选版本 → 带范围 → 上传包 → 转测单。"""
    if D.role() not in ('admin', 'user'):
        return _deny('当前账号是访客，不能新建测试任务')

    products = _products()
    product = (request.values.get('product') or '').strip()
    version = (request.values.get('version') or '').strip()
    # v17.8.22：从 WBS/版本页带过来的链接可能只有版本号没有产品码，
    # 原来会拼出“|5.3.0”这种半截范围标识；这里按版本号回查产品补上。
    if version and not product:
        try:
            vcon = get_plugin_db('version_plan')
            vrow = vcon.execute(
                'SELECT product_code FROM version_plan_versions WHERE version_no=? '
                'AND COALESCE(product_code,"")<>"" ORDER BY id DESC LIMIT 1', (version,)).fetchone()
            if vrow:
                product = (vrow['product_code'] or '').strip()
        except Exception:
            pass
    # 版本主状态由需求/WBS/测试事实自动推进；先对齐再渲染下拉和门禁，避免页面显示过期状态。
    if product and version:
        try:
            import version_chain
            version_chain.reconcile_version_status(version, product)
        except Exception:
            pass
    # v17.8.20：产品未选时不把全公司版本堆进下拉，避免先选版本再选产品导致产品/版本串台。
    versions = _version_options(product) if product else []
    preview = None
    prefill = _version_task_prefill(product, version) if product and version else {}
    form_keys = ('owner', 'test_start_date', 'test_end_date', 'plan_release_date', 'description',
                 'software_version_code', 'product_manager', 'test_manager', 'download_url',
                 'focus_points', 'basic_features', 'new_features', 'regression_defects',
                 'extra_items', 'external_link', 'file_note')
    effective = {}
    explicit = {}
    for key in form_keys:
        raw = (request.values.get(key) or '').strip() if key in request.values else ''
        explicit[key] = bool(raw)
        # 自动预览的 GET 会把空字段一起带上；空值不能盖掉版本规划刚带出的默认值。
        effective[key] = raw or (prefill.get(key) or '').strip()
    if product and version:
        try:
            import version_chain
            import test_design
            snap = version_chain.version_snapshot(version, product)
            demands = []
            for d in snap.get('demands') or []:
                item = dict(d)
                try:
                    summary = test_design.summary_for(d)
                    item['case_count'] = summary.get('case_total') or 0
                    item['dev_plan'] = summary.get('dev_plan') or item.get('dev_plan') or ''
                    item['change_scope'] = summary.get('change_scope') or item.get('change_scope') or ''
                except Exception:
                    item['case_count'] = 0
                demands.append(item)
            existing = D.q('SELECT id, name FROM %s WHERE COALESCE(product_code,"")=? AND '
                           'COALESCE(target_version,"")=? AND COALESCE(archived_at,"")="" ORDER BY id DESC'
                           % D.t('qt_campaigns'), (product, version))
            preview = {
                'snap': snap,
                'demands': demands,
                'base_count': len(D.baseline_cases(product_code=product)),
                'case_count': sum(int(x.get('case_count') or 0) for x in demands),
                'existing': existing[0] if existing else None,
            }
        except Exception as exc:
            flash('读取版本范围失败：%s' % exc, 'error')

    # 版本快照拿到后再补一次默认值；首次从“未选版本”刷新过来时，顶部预填还是空的。
    if product and version:
        prefill = _version_task_prefill(product, version, (preview or {}).get('snap') or {})
        for key in form_keys:
            if not explicit.get(key):
                effective[key] = (prefill.get(key) or '').strip()

    if request.method == 'POST':
        # 新建任务不再要求产品负责人：普通用户也能为公开版本发起测试，
        # 建好之后任务 owner、执行人与缺陷处理人按具体人员收口。
        version_status = ''
        # 已发布版本的“回归测试”不是重新转测：复用原任务，新开一轮 REG 迭代。
        if (request.form.get('regression') or '').strip() in ('1', 'on', 'true') and product and version:
            camp_row = D.one('SELECT * FROM %s WHERE COALESCE(product_code,"")=? AND COALESCE(target_version,"")=? '
                             'AND COALESCE(archived_at,"")="" ORDER BY id DESC LIMIT 1'
                             % D.t('qt_campaigns'), (product, version))
            if camp_row:
                rid = _start_regression_round(camp_row, version, product)
                flash('已为已发布版本 %s 创建回归迭代，测试范围已带入本版需求与基础回归用例' % version, 'success')
                return redirect(url_for('dept_testing.round_detail', rid=rid, tab='order'))
        if product and version:
            try:
                import version_chain as _vc
                _vc.reconcile_version_status(version, product)
            except Exception:
                pass
            try:
                vcon = get_plugin_db('version_plan')
                row = vcon.execute('SELECT status FROM version_plan_versions WHERE version_no=? AND product_code=?',
                                   (version, product)).fetchone()
                version_status = (row['status'] if row else '') or ''
            except Exception:
                version_status = ''
        if version_status in ('已发布', '已归档'):
            flash('版本 %s 已%s，不能再发起转测；如需补测请新建补测版本。已保留你填写的转测单内容。' % (version, version_status), 'error')
        elif not product or not version:
            flash('请选择产品和版本', 'error')
        elif preview and preview.get('existing'):
            flash('该产品+版本已有测试任务「%s」，不能重复创建；请进入已有任务，或在任务内新建补测迭代。'
                  % preview['existing']['name'], 'error')
            return redirect(url_for('dept_testing.task_detail', cid=preview['existing']['id']))  # 已有任务，直接带走
        elif not (request.form.get('owner') or '').strip():
            flash('请填写测试负责人（接测人）：产品负责人建任务时不能默认把自己当成测试执行人', 'error')
        elif (request.form.get('owner') or '').strip() not in {
                x for u in _platform_users() for x in ((u.get('username') or ''), (u.get('display_name') or '')) if x
        }:
            flash('测试负责人「%s」不是系统里的有效账号或姓名，请从人员中选择，避免任务没人能接测。'
                  % (request.form.get('owner') or '').strip(), 'error')
        elif (request.form.get('test_start_date') or '').strip() and (request.form.get('test_end_date') or '').strip() \
                and (request.form.get('test_start_date') or '') > (request.form.get('test_end_date') or ''):
            flash('测试结束日期不能早于开始日期', 'error')
        elif not (request.form.get('software_version_code') or '').strip():
            flash('软件版本编号必填：公司规则人工填写一次，全公司唯一', 'error')
        else:
            code = (request.form.get('software_version_code') or '').strip()
            if not re.match(r'^[A-Za-z0-9._/\- ]{1,64}$', code):
                flash('软件版本编号只能包含字母、数字和 - _ . / 空格，长度 1–64', 'error')
            else:
                owner = D.swcode_owner(code, 0)
                if owner:
                    flash('软件版本编号「%s」已被转测单 %s 使用，全公司不能重复'
                          % (code, owner.get('software_version') or owner.get('id')), 'error')
                else:
                    try:
                        import version_chain
                        result = version_chain.create_version_transfer(
                            version, product, D.my_name(), confirm=True)
                        cid = int(result['campaign']['id'])
                        rid = int(result['round']['id'])
                        D.run('UPDATE %s SET start_date=?, end_date=?, updated_at=? WHERE id=?'
                              % D.t('qt_rounds'),
                              ((request.form.get('test_start_date') or '').strip(),
                               (request.form.get('test_end_date') or '').strip(), D.now(), rid))
                        bundle = result.get('bundle') or {}
                        # 新增设计是「版本规划需求清单」勾选，不是自由文本；临时新增单独备注。
                        form_scope = (request.form.get('new_feature_scope') or '').strip()
                        current_scope = '%s|%s' % (product, version)
                        # 版本切换后旧勾选已经失效：按新版本默认全选；同版本内才尊重用户的取消勾选。
                        if form_scope and form_scope != current_scope:
                            code_list = []
                            use_all_requirements = True
                        elif form_scope:
                            code_list = [str(x).strip() for x in request.form.getlist('new_feature_codes')
                                         if str(x).strip()]
                            use_all_requirements = False
                        elif 'new_feature_present' in request.form:
                            code_list = [str(x).strip() for x in request.form.getlist('new_feature_codes')
                                         if str(x).strip()]
                            use_all_requirements = False
                        else:
                            code_list = []
                            use_all_requirements = True
                        req_rows = D.q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NULL'
                                       % D.t('qt_requirements'), (cid,))
                        by_code = {(r.get('code') or ''): r for r in req_rows}
                        if use_all_requirements:
                            selected = list(by_code.values())
                        else:
                            selected = [by_code[c] for c in code_list if c in by_code]
                        selected_ids = [int(r['id']) for r in selected]
                        new_note = (request.form.get('new_features') or '').strip()
                        new_text = '\n'.join('- %s %s' % (r.get('code') or '', r.get('title') or '')
                                              for r in selected)
                        if new_note:
                            new_text = (new_text + '\n' if new_text else '') + '临时新增/说明：' + new_note
                        fields = {
                            'software_version_code': code,
                            # 新建页只保留第 2 段“文件获取方式/下载地址”一个入口，
                            # 这里把 external_link 作为下载地址兜底；详情页仍可单独改 download_url。
                            'download_url': (request.form.get('download_url') or request.form.get('external_link') or '').strip(),
                            'product_manager': (request.form.get('product_manager') or '').strip()
                                                or _task_recipient_owner(product),
                            # v17.8.20：接测人只有一个口径：第 1 段“测试负责人（接测人）”。
                            # 转测单里的 test_manager 与它同步，避免截图里 guest_qa / ops 两处不一致。
                            'test_manager': _display_user((request.form.get('owner') or '').strip())
                                            or (request.form.get('test_manager') or '').strip(),
                            'new_features': new_text,
                            'new_feature_req_ids': json.dumps(selected_ids),
                            'new_feature_note': new_note,
                            'regression_defects': (request.form.get('regression_defects') or '').strip(),
                            'regression_note': (request.form.get('regression_defects') or '').strip(),
                            'basic_features': (request.form.get('basic_features') or '').strip(),
                            'focus_points': (request.form.get('focus_points') or '').strip(),
                            'sections_json': json.dumps(_parse_extra_items(request.form.get('extra_items')),
                                                       ensure_ascii=False),
                            'confirm_status': '待研发确认',
                            'updated_by': D.my_name(), 'updated_at': D.now(),
                        }
                        sets = ', '.join('%s=?' % k for k in fields)
                        D.run('UPDATE %s SET %s WHERE round_id=?' % (D.t('qt_transfers'), sets),
                              tuple(fields.values()) + (rid,))
                        D.run('UPDATE %s SET owner=?, plan_release_date=?, description=?, updated_at=? WHERE id=?'
                              % D.t('qt_campaigns'),
                              ((request.form.get('owner') or '').strip() or D.my_name(),
                               (request.form.get('plan_release_date') or '').strip(),
                               (request.form.get('description') or '').strip(), D.now(), cid))
                        try:
                            from .qt_lean import _sync_campaign_confirm, _sync_batch_confirm
                            _sync_campaign_confirm(cid, '待研发确认', code)
                            _sync_batch_confirm(cid, '待研发确认', code, rid)
                        except Exception:
                            pass
                        files = [f for f in request.files.getlist('files') if f and f.filename]
                        note = (request.form.get('file_note') or '').strip()
                        saved, skipped = _save_bundle_files(cid, rid, bundle, files, note)
                        # v17.11.6.0：新建页先上传的暂存文件，建任务成功后搬进正式转测包。
                        staged = [f['name'] for f in _stage_files()]
                        if bundle and staged:
                            s2, k2 = _save_staged_files(cid, rid, bundle, staged, note)
                            saved += s2
                            skipped += k2
                        if staged:
                            _stage_clear()
                        if bundle and not files and not staged and (request.form.get('external_link') or '').strip():
                            D.run('UPDATE %s SET external_link=? WHERE id=?' % D.t('qt_transfer_bundles'),
                                  ((request.form.get('external_link') or '').strip(), bundle['id']))
                        msg = '测试任务已创建：%s。转测单已提交研发确认，确认并接测后才能执行。' % result['campaign']['name']
                        if saved:
                            msg += ' 已上传 %d 个被测文件。' % saved
                        if skipped:
                            msg += ' %d 个文件超过 200MB 已跳过。' % skipped
                        flash(msg, 'success')
                        return redirect(url_for('dept_testing.task_detail', cid=cid, tab='transfer', rid=rid))
                    except Exception as exc:
                        flash('创建失败：%s' % exc, 'error')

    selected_existing = (preview or {}).get('existing')
    transfer_reqs = []
    for d in ((preview or {}).get('demands') or []):
        transfer_reqs.append({'id': 0, 'code': d.get('no') or '', 'title': d.get('title') or '',
                              'module': d.get('module') or d.get('demand_type') or '',
                              'source': d.get('source') or '需求工单',
                              'demand_no': d.get('no') or '',
                              'change_scope': d.get('change_scope') or ''})
    # 新建页和任务详情共用一套转测单字段：这里把版本规划/上一轮任务的可靠值作为默认值，
    # 用户手填的值优先；GET 预览时也不会因为刷新被清空。
    if preview and prefill:
        try:
            prefill = _version_task_prefill(product, version, preview.get('snap') or {})
        except Exception:
            pass
    transfer = {
        'software_version_code': effective.get('software_version_code') or '',
        'download_url': effective.get('download_url') or '',
        'product_manager': effective.get('product_manager') or '',
        'test_manager': effective.get('test_manager') or '',
        'focus_points': effective.get('focus_points') or '',
        'basic_features': effective.get('basic_features') or '',
        'new_feature_note': effective.get('new_features') or '',
        'regression_note': effective.get('regression_defects') or '',
    }
    form_scope = (request.values.get('new_feature_scope') or '').strip()
    current_scope = '%s|%s' % (product, version)
    if form_scope and form_scope != current_scope:
        # 产品/版本已切换，旧的勾选不能带到新版本范围；按新版本默认全选。
        new_feature_codes = [x['code'] for x in transfer_reqs if x.get('code')]
    elif form_scope or 'new_feature_codes' in request.values:
        new_feature_codes = [str(x).strip() for x in request.values.getlist('new_feature_codes')
                             if str(x).strip()]
    else:
        new_feature_codes = [x['code'] for x in transfer_reqs if x.get('code')]
    return render_template('qt_lean_task_new.html', **_ctx(
        page='tasks', products=products, product=product, version=version, versions=versions,
        preview=preview, selected_existing=selected_existing,
        gate=_task_gate(preview, product, version),
        today=(effective.get('plan_release_date') or datetime.now().strftime('%Y-%m-%d')),
        owner_value=effective.get('owner') or '',
        test_start_value=effective.get('test_start_date') or '',
        test_end_value=effective.get('test_end_date') or '',
        plan_release_value=effective.get('plan_release_date') or '',
        description_value=effective.get('description') or '',
        users=_platform_users(),
        can_create_task=_is_product_owner_code(product) if product else True,
        transfer=transfer, camp={}, bundle=None, can_edit_transfer=True,
        extra_text=effective.get('extra_items') or '',
        external_link_value=effective.get('external_link') or '',
        file_note_value=effective.get('file_note') or '',
        # v17.11.6.0：新建页“被测文件”是暂存区，页面渲染时必须带出已暂存清单，
        # 否则局部刷新能看见、一刷新页面又变成空态（暂存文件看着像丢了）。
        staged_files=_stage_files(),
        transfer_reqs=transfer_reqs, new_req_ids=[], new_feature_codes=new_feature_codes,
        defects=[], defect_total=0, defect_open_total=0, transfer_pick_defects=[], fix_ids=[], regression_selected_ids=[],
        selected_defect_rows=[],
        dev_confirm={}, dev_directions=[], dev_ready=False))


def _upload_root():
    # 放在 data/ 下，随平台“business.db + data 目录”备份一起归档
    base = os.path.dirname(os.path.abspath(current_app.config['DATABASE']))
    root = os.path.join(base, 'data', 'dept_testing_uploads')
    os.makedirs(root, exist_ok=True)
    return root


def _legacy_upload_root():
    base = os.path.dirname(os.path.abspath(current_app.config['DATABASE']))
    return os.path.join(base, 'dept_testing_uploads')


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
    return redirect(url_for('dept_testing.home'))


# ==================== 转测任务 ====================
@blueprint.route('/campaigns')
def campaigns():
    """旧任务列表停止作为可写入口，统一回到部门测试的测试任务页。"""
    return redirect(url_for('dept_testing.tasks'))


@blueprint.route('/campaigns/new', methods=['POST'])
def campaign_new():
    """旧建任务表单只保留兼容跳转，新建统一走 /tasks/new。"""
    return redirect(url_for('dept_testing.task_new'))


@blueprint.route('/campaigns/<int:cid>')
def campaign_detail(cid):
    """旧版完整视图收敛为跳转，不再提供第二套可写页面。"""
    tab_map = {'order': 'transfer', 'transfer': 'transfer', 'scope': 'scope', 'exec': 'exec',
               'defects': 'defects', 'report': 'report', 'artifacts': 'transfer'}
    return redirect(url_for('dept_testing.task_detail', cid=cid,
                            tab=tab_map.get((request.args.get('tab') or '').strip(), 'transfer'),
                            rid=request.args.get('rid') or None))


@blueprint.route('/campaigns/<int:cid>/update', methods=['POST'])
def campaign_update(cid):
    c = _campaign_or_404(cid)
    if not c:
        return redirect(url_for('dept_testing.campaigns'))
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
    return redirect(url_for('dept_testing.campaign_detail', cid=cid))


@blueprint.route('/campaigns/<int:cid>/archive', methods=['POST'])
def campaign_archive(cid):
    c = _campaign_or_404(cid)
    if not c:
        return redirect(url_for('dept_testing.campaigns'))
    if not D.is_admin():
        return _deny('只有测试管理员可以归档 / 恢复任务')
    target = 'archived' if c['status'] == 'active' else 'active'
    progress = D.campaign_progress(cid)
    if target == 'archived' and not progress.get('can_archive'):
        flash('还不能归档：%s。' % '；'.join(progress.get('archive_blockers') or ['请先补齐发布报告与产物']), 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid))
    D.run('UPDATE %s SET status=?, archived_at=?, updated_at=? WHERE id=?' % D.t('qt_campaigns'),
          (target, D.now() if target == 'archived' else None, D.now(), cid))
    flash('任务已%s' % ('归档（只读）' if target == 'archived' else '恢复'), 'success')
    return redirect(url_for('dept_testing.campaign_detail', cid=cid))


@blueprint.route('/campaigns/<int:cid>/demand-link', methods=['POST'])
def campaign_demand_link(cid):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    n = D.link_demand(cid)
    for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)):
        D.sync_round(r['id'])
    flash('按「标题 + 版本 + 产品」自动关联平台需求工单：新增 %d 条' % n, 'success')
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='reqs'))


# ==================== 迭代 ====================
@blueprint.route('/campaigns/<int:cid>/rounds/new', methods=['POST'])
def round_new(cid):
    c = _campaign_or_404(cid)
    if not c:
        return redirect(url_for('dept_testing.campaigns'))
    if not (D.can_edit(c) or _is_product_owner_code(c.get('product_code'))):
        return _deny('只有产品负责人、任务负责人或测试管理员可以新建迭代')
    version_no = D.normalize_version(request.form.get('version_no') or '')
    if not version_no:
        flash('请填写迭代版本号；它是本迭代在任务内的唯一标识', 'error')
        return _next_url(url_for('dept_testing.campaign_detail', cid=cid, tab='rounds'))
    if _round_version_exists(cid, version_no):
        flash('版本号 %s 已存在于本任务，请换一个版本号' % version_no, 'error')
        return _next_url(url_for('dept_testing.campaign_detail', cid=cid, tab='rounds'))
    name = (request.form.get('name') or '').strip() or version_no
    description = (request.form.get('description') or '').strip()
    if not description:
        flash('请填写本迭代修改点：本次改了什么、为什么需要这一轮迭代', 'error')
        return _next_url(url_for('dept_testing.campaign_detail', cid=cid, tab='rounds'))
    n = D.scalar('SELECT COUNT(*) FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)) + 1
    pure = 1 if (request.form.get('pure_regression') or '').strip() in ('1', 'on', 'true') else 0
    pure_reason = (request.form.get('pure_regression_reason') or '').strip()
    rid = D.run('INSERT INTO %s(campaign_id, name, description, iteration_no, version_no, is_release, start_date, '
                'end_date, pure_regression, pure_regression_reason, status, created_by, created_at, updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,"准备中",?,?,?)'
                % D.t('qt_rounds'),
                (cid, name, description, n, version_no, 0,
                 (request.form.get('start_date') or '').strip(), (request.form.get('end_date') or '').strip(),
                 pure, pure_reason, D.me(), D.now(), D.now()))
    # 新迭代默认继承上一轮的版本需求范围；纯回归迭代不继承，允许 0 条需求。
    prev = D.one('SELECT id FROM %s WHERE campaign_id=? AND id!=? ORDER BY id DESC LIMIT 1'
                 % D.t('qt_rounds'), (cid, rid))
    if pure:
        inherit = set()
    elif prev:
        inherit = D.scope_requirement_ids(prev['id'])
    else:
        inherit = {x['id'] for x in D.task_requirements(cid)}
    for req_id in sorted(inherit):
        if D.one('SELECT 1 FROM %s WHERE id=? AND deleted_at IS NULL' % D.t('qt_requirements'), (req_id,)):
            D.run('INSERT OR IGNORE INTO %s(round_id, requirement_id, updated_at) VALUES (?,?,?)'
                  % D.t('qt_iter_reqs'), (rid, req_id, D.now()))
    fix_count = D.set_round_fix_defects(rid, request.form.getlist('fix_defect_ids'))
    # 新迭代立即生成可执行范围：否则页面能看到需求，但执行页/范围用例为空。
    for case_id in sorted(D.effective_case_ids(rid)):
        D.run('INSERT OR IGNORE INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
              % D.t('qt_iter_cases'), (rid, case_id, D.now()))
    D.sync_round(rid)
    # 每个迭代都必须有转测单：回归轮次如果只建了轮次没有单，会停在“准备中”，
    # 转测/接测链路整段断掉。这里先落一张待补资料的转测单，页面可直接续填。
    if not D.one('SELECT id FROM %s WHERE round_id=?' % D.t('qt_transfers'), (rid,)):
        D.run('INSERT INTO %s(round_id, software_version, product_manager, test_manager, updated_by, updated_at) '
              'VALUES (?,?,?,?,?,?)' % D.t('qt_transfers'),
              (rid, version_no, (c.get('owner') or '').strip(), D.my_name(), D.my_name(), D.now()))
    flash('迭代 %s 已创建%s，转测单已同步生成；去「转测单」核对修改点、回归缺陷和被测文件，测试范围会自动生成'
          % (version_no, '，已带入 %d 条修复缺陷' % fix_count if fix_count else ''), 'success')
    nxt = (request.form.get('next') or '').strip()
    if nxt.startswith('/') and not nxt.startswith('//'):
        sep = '&' if '?' in nxt else '?'
        return redirect(nxt + sep + 'rid=%d' % rid)
    return redirect(url_for('dept_testing.round_detail', rid=rid, tab='order'))


@blueprint.route('/rounds/<int:rid>')
def round_detail(rid):
    r = _round_or_404(rid)
    if not r:
        flash('迭代不存在', 'error')
        return redirect(url_for('dept_testing.index'))
    tab_map = {'order': 'transfer', 'transfer': 'transfer', 'scope': 'scope', 'exec': 'exec',
               'defects': 'defects', 'report': 'report', 'artifacts': 'transfer'}
    return redirect(url_for('dept_testing.task_detail', cid=r['campaign_id'],
                            tab=tab_map.get((request.args.get('tab') or 'order').strip(), 'transfer'),
                            rid=rid))

@blueprint.route('/rounds/<int:rid>/update', methods=['POST'])
def round_update(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('dept_testing.index'))
    if not D.can_edit_round(r) or r['status'] in ('已完成', '已归档'):
        flash('这个迭代已经完成，版本号、日期和范围都已冻结为发布证据，不能再改。'
              '发布后要补测或修正，请在任务页新建回归轮。', 'error')
        return _next_url(url_for('dept_testing.task_detail', cid=r['campaign_id'], tab='exec', rid=rid))
    version_no = D.normalize_version(request.form.get('version_no') or '')
    # 独立测试轮次没有版本号：允许留空编辑日期/名称，其余版本规则的判定照旧
    _camp_row = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_campaigns'), (r['campaign_id'],)) or {}
    _indep = D.is_independent_task(_camp_row)
    if not version_no and not _indep:
        flash('迭代版本号不能为空', 'error')
        return _next_url(url_for('dept_testing.round_detail', rid=rid, tab='order'))
    if version_no and _round_version_exists(r['campaign_id'], version_no, exclude_rid=rid):
        flash('版本号 %s 已被本任务其他迭代占用，请换一个版本号' % version_no, 'error')
        return _next_url(url_for('dept_testing.round_detail', rid=rid, tab='order'))
    old_bundle = D.active_bundle(rid)
    if old_bundle and version_no and (old_bundle.get('version_no') or '') != version_no:
        if D.transfer_of(rid):
            flash('本轮已保存转测单并绑定转测包，版本号不能直接改；如确需改版本，请新建迭代或先删除本轮重来', 'error')
            return _next_url(url_for('dept_testing.round_detail', rid=rid, tab='order'))
        D.run('UPDATE %s SET version_no=? WHERE id=?' % D.t('qt_transfer_bundles'),
              (version_no, old_bundle['id']))
    name = (request.form.get('name') or '').strip() or version_no or (r.get('name') or '')
    # 发布 / 取消发布走独立入口（任务页「标记发布 / 取消发布」），编辑迭代不再隐式改变发布状态
    pure = 1 if (request.form.get('pure_regression') or '').strip() in ('1', 'on', 'true') else 0
    pure_reason = (request.form.get('pure_regression_reason') or '').strip()
    D.run('UPDATE %s SET name=?, description=?, version_no=?, start_date=?, end_date=?, '
          'pure_regression=?, pure_regression_reason=?, updated_at=? WHERE id=?'
          % D.t('qt_rounds'),
          (name, (request.form.get('description') or '').strip(), version_no,
           (request.form.get('start_date') or '').strip(), (request.form.get('end_date') or '').strip(),
           pure, pure_reason, D.now(), rid))
    if request.form.get('fix_present'):
        D.set_round_fix_defects(rid, request.form.getlist('fix_defect_ids'))
    D.sync_round(rid)
    flash('迭代信息已保存', 'success')
    if (request.form.get('next') or '').strip():
        return _next_url(url_for('dept_testing.task_detail', cid=r['campaign_id'], tab='transfer', rid=rid))
    return redirect(url_for('dept_testing.round_detail', rid=rid, tab='order'))


@blueprint.route('/rounds/<int:rid>/release', methods=['POST'])
def round_release(rid):
    """标记 / 取消发布版本。旧系统口径：完成执行且已有转测报告才能标记发布。"""
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('dept_testing.index'))
    if not D.can_edit_round(r) or r['status'] == '已归档':
        return _deny('迭代已归档，不能再调整发布状态')
    want = (request.form.get('release') or '').strip() == '1'
    if want:
        stats = D.round_stats(rid)
        report_n = D.scalar('SELECT COUNT(*) FROM %s WHERE round_id=?' % D.t('qt_reports'), (rid,)) or 0
        ok_release, why = _release_gate_fn(stats.get('case_total'), stats.get('notrun'), report_n)
        if not ok_release:
            flash('%s，不能标记发布' % why, 'error')
            return _next_url(url_for('dept_testing.campaign_detail', cid=r['campaign_id'], tab='rounds'))
        # 同一任务仅一个发布版本
        D.run('UPDATE %s SET is_release=0 WHERE campaign_id=? AND id!=?' % D.t('qt_rounds'),
              (r['campaign_id'], rid))
        D.run('UPDATE %s SET is_release=1, updated_at=? WHERE id=?' % D.t('qt_rounds'), (D.now(), rid))
        try:
            info = _auto_archive_release(r['campaign_id'], rid)
            flash('已标记为发布版本，并自动归档总体报告、发布说明、各迭代报告与执行附件（%s）'
                  % '，'.join(info), 'success')
        except Exception as e:
            flash('已标记为发布版本，但发布产物自动归档失败：%s。可到「发布产物」手动生成。' % e, 'warning')
    else:
        D.run('UPDATE %s SET is_release=0, updated_at=? WHERE id=?' % D.t('qt_rounds'), (D.now(), rid))
        flash('已取消发布标记；任务下当前没有发布版本。', 'success')
    D.sync_round(rid)
    if (request.form.get('next') or '').strip():
        return _next_url(url_for('dept_testing.task_detail', cid=r['campaign_id'], tab='transfer', rid=rid))
    return redirect(url_for('dept_testing.campaign_detail', cid=r['campaign_id'], tab='rounds'))


@blueprint.route('/rounds/<int:rid>/status', methods=['POST'])
def round_status(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('dept_testing.index'))
    if not D.can_edit_round(r):
        return _deny()
    target = (request.form.get('status') or '').strip()
    if target not in D.ROUND_STATUS:
        flash('状态不合法', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid))
    if r['status'] in ('已完成', '已归档') and target != r['status']:
        flash('这个迭代已经完成，不能回退到「%s」改执行结果或缺陷。'
              '发布后需要重测，请在任务页新建回归轮，原轮次保留发布证据。' % target, 'error')
        return redirect(url_for('dept_testing.task_detail', cid=r['campaign_id'], tab='exec', rid=rid))
    if target in ('测试中', '已完成'):
        tr = D.transfer_of(rid) or {}
        if (tr.get('confirm_status') or '').strip() not in ('已接收', '已完成'):
            flash('转测单还没完成研发确认和测试接测，不能进入测试或完成迭代', 'error')
            return redirect(url_for('dept_testing.round_detail', rid=rid, tab='transfer'))
    if target == '已完成':
        ok, reason = D.complete_round(rid, (request.form.get('conclusion') or '').strip())
        if not ok:
            flash(reason or '暂不满足完成条件', 'error')
            return redirect(url_for('dept_testing.round_detail', rid=rid, tab='exec'))
        flash('迭代已完成，测试批次同步为「测试完成」。下一步：在「报告与完成」页核对结果，然后去版本发布评审提交给产品负责人确认。', 'success')
        return redirect(url_for('dept_testing.task_detail', cid=r['campaign_id'], tab='report', rid=rid))
    if target in ('准备中', '测试中'):
        D.run('UPDATE %s SET status=?, conclusion="", completed_by="", completed_at=NULL, case_snapshot="", updated_at=? WHERE id=?'
              % D.t('qt_rounds'), (target, D.now(), rid))
    else:
        D.run('UPDATE %s SET status=?, updated_at=? WHERE id=?' % D.t('qt_rounds'), (target, D.now(), rid))
    D.sync_round(rid)
    flash('迭代状态已改为「%s」' % target, 'success')
    return redirect(url_for('dept_testing.round_detail', rid=rid))


# ==================== 转测单 ====================
@blueprint.route('/rounds/<int:rid>/order', methods=['POST'])
def order_save(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('dept_testing.index'))
    # 经典版口径：全部登录用户可填写，仅归档迭代只读
    if not D.can_view() or r['status'] == '已归档':
        return _deny('迭代已归档，转测单只读')
    f = request.form
    existing = D.transfer_of(rid)
    bundle = _round_bundle_for_order(rid)
    legacy_order = False
    if not bundle:
        # 存量兼容：v17.8.0.0 及更早的转测单只有手填版本/链接，没有转测包。
        # 新迭代没有历史转测单，仍然必须上传包；历史单允许保存但明确提示未绑定。
        if existing and ((existing.get('software_version') or '').strip() or (existing.get('download_url') or '').strip()):
            legacy_order = True
        else:
            flash('请先上传本轮被测文件，系统生成转测包后再保存转测单；没有包的转测单不能提交', 'error')
            return redirect(url_for('dept_testing.round_detail', rid=rid, tab='order'))
    if bundle and bundle.get('status') != '有效':
        flash('本轮转测包已被替代，请先上传新包，或在页面选择当前有效包', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='order'))
    bundle_files = D.bundle_files(bundle['id']) if bundle else []
    if bundle and not bundle_files and not (bundle.get('external_link') or '').strip():
        flash('转测包 %s 没有文件也没有外部链接，请重新上传' % bundle['bundle_no'], 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='order'))
    if bundle and bundle_files:
        primary = next((x for x in bundle_files if x.get('is_primary')), bundle_files[0])
        path = _artifact_path(primary)
        if not os.path.exists(path):
            flash('转测包 %s 的主包文件已丢失，不能保存转测单；请重新上传' % bundle['bundle_no'], 'error')
            return redirect(url_for('dept_testing.round_detail', rid=rid, tab='order'))
        if not (primary.get('sha256') or '').strip():
            sha = _sha256_path(path)
            D.run('UPDATE %s SET sha256=? WHERE id=?' % D.t('qt_artifacts'), (sha, primary['id']))
            primary['sha256'] = sha
    software_version = ((bundle.get('version_no') if bundle else '') or r['version_no'] or (f.get('software_version') or '')).strip()
    download_url = (f.get('download_url') or '').strip() or ((bundle.get('external_link') if bundle else '') or '').strip()
    bundle_id = int(bundle['id']) if bundle else 0
    req_ids = {x['id']: x for x in D.q(
        'SELECT * FROM %s WHERE deleted_at IS NULL AND (campaign_id=? OR campaign_id=0)'
        % D.t('qt_requirements'), (r['campaign_id'],))}
    new_ids = [int(x) for x in f.getlist('new_feature_req_ids') if x.isdigit() and int(x) in req_ids]
    base_ids = [int(x) for x in f.getlist('basic_feature_req_ids') if x.isdigit() and int(x) in req_ids]

    # 回归缺陷按 BUG-xxxx 编号选择，不再用描述当值
    selected_nos = []
    for raw in f.getlist('regression_defects'):
        m = re.match(r'^BUG-(\d+)$', (raw or '').strip(), re.I)
        if m:
            selected_nos.append(int(m.group(1)))
    selected_nos = list(dict.fromkeys(selected_nos))
    defect_rows = []
    if selected_nos:
        defect_rows = D.q('SELECT * FROM %s WHERE campaign_id=? AND id IN (%s)'
                          % (D.t('qt_defects'), ','.join('?' * len(selected_nos))),
                          (r['campaign_id'],) + tuple(selected_nos))
    bug_nos = [D.defect_no(d) for d in defect_rows]

    sections = {
        'new_features': _read_order_sections_from_form('new'),
        'regression_defects': _read_order_sections_from_form('regression'),
        'basic_features': _read_order_sections_from_form('basic'),
        'focus_points': _read_order_sections_from_form('focus'),
    }
    # 已选需求/缺陷只保存在 *_ids / *_nos 里，不再自动混入「未分领域」文本。
    # 这样“选择范围”和“分域说明”是两条清晰的线：勾选不会产生看不见的文本，
    # 用户删掉文本也不会在下次保存时被系统重新塞回来。

    texts = {field: _serialize_order_sections(sections[field]) for _, _, field in ORDER_BLOCKS}
    values = (rid, bundle_id, software_version, (f.get('hw_sn') or '').strip(),
              download_url, (f.get('product_manager') or '').strip(),
              (f.get('test_manager') or '').strip(), texts['new_features'],
              json.dumps(new_ids), texts['regression_defects'], json.dumps(bug_nos),
              texts['basic_features'], json.dumps(base_ids),
              texts['focus_points'], json.dumps(sections, ensure_ascii=False), D.my_name(), D.now())
    if existing:
        D.run('UPDATE %s SET bundle_id=?, software_version=?, hw_sn=?, download_url=?, product_manager=?, test_manager=?, '
              'new_features=?, new_feature_req_ids=?, regression_defects=?, regression_defect_nos=?, '
              'basic_features=?, basic_feature_req_ids=?, focus_points=?, sections_json=?, updated_by=?, updated_at=? WHERE round_id=?'
              % D.t('qt_transfers'), values[1:] + (rid,))
    else:
        D.run('INSERT INTO %s(round_id, bundle_id, software_version, hw_sn, download_url, product_manager, test_manager, '
              'new_features, new_feature_req_ids, regression_defects, regression_defect_nos, basic_features, '
              'basic_feature_req_ids, focus_points, sections_json, updated_by, updated_at) '
              'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_transfers'), values)
    D.sync_round(rid)
    if legacy_order:
        flash('历史转测单已保存，但它还没有绑定转测包，无法形成“版本—文件—指纹”追溯；请尽快在转测单页上传本轮被测文件', 'warning')
    else:
        flash('转测单已保存并绑定转测包 %s（版本 %s），测试范围按「新增设计 + 基线功能 + 回归缺陷」自动刷新'
              % (bundle['bundle_no'], software_version or '-'), 'success')
    return redirect(url_for('dept_testing.round_detail', rid=rid, tab='order'))


@blueprint.route('/rounds/<int:rid>/order/export')
def order_export(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('dept_testing.index'))
    o = D.transfer_of(rid)
    sections = _load_order_sections(o)
    bundle = D.bundle_by_id(o.get('bundle_id')) or D.active_bundle(rid)
    bundle_files = D.bundle_files(bundle['id']) if bundle else []
    primary = next((x for x in bundle_files if x.get('is_primary')), bundle_files[0] if bundle_files else None)
    rows = []
    base = [('转测包编号', bundle.get('bundle_no') if bundle else ''),
            ('被测文件', primary.get('file_name') if primary else (bundle.get('external_link') if bundle else '')),
            ('文件指纹', primary.get('sha256') if primary else ''),
            ('软件版本', o.get('software_version') or (bundle.get('version_no') if bundle else '') or r['version_no']),
            ('硬件型号', o.get('hw_sn')), ('获取链接', o.get('download_url') or (bundle.get('external_link') if bundle else '')),
            ('产品经理', o.get('product_manager')), ('测试经理', o.get('test_manager'))]
    for k, v in base:
        rows.append([k, v or ''])
    support_files = [x for x in bundle_files if not primary or x['id'] != primary['id']]
    for idx, x in enumerate(support_files, 1):
        digest = (x.get('sha256') or '')[:12]
        rows.append(['转测包配套文件 %d' % idx,
                     '%s%s' % (x.get('file_name') or x.get('title') or '',
                               (' · SHA256 %s…' % digest) if digest else '')])
    for _, label, field in ORDER_BLOCKS:
        req_key = {'new_features': 'new_feature_req_ids',
                   'basic_features': 'basic_feature_req_ids'}.get(field)
        selected = _order_selected_reqs(o, req_key) if req_key else []
        for req in selected:
            rows.append(['%s / 已选需求' % label, '%s %s' % (req.get('code') or '', req.get('title') or '')])
        if field == 'regression_defects':
            for d in _order_selected_defects(o, r['campaign_id']):
                rows.append(['%s / 已选缺陷' % label, '%s %s' % (D.defect_no(d), (d.get('description') or '')[:200])])
                any_item = True
        any_item = bool(selected) or (field == 'regression_defects' and bool(_order_selected_defects(o, r['campaign_id'])))
        for domain in ORDER_DOMAINS + [ORDER_UNGROUPED]:
            for item in sections.get(field, {}).get(domain, []):
                if item:
                    rows.append(['%s / %s' % (label, domain), item])
                    any_item = True
        if not any_item:
            legacy = (o.get(field) or '').strip()
            rows.append([label, legacy or '无'])
    data = _excel().build_sheet(['领域 / 字段', '内容'], rows, '转测单')
    name = '转测单_%s_%s.xlsx' % (r['campaign'].get('product_code') or 'QT',
                                 (r['version_no'] or 'round%s' % rid).replace('/', '-'))
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ==================== 执行 ====================
# 老迭代执行页（qt_round）已于 v17.11.1.0 下线，执行统一走任务页 task_exec_save。
def _sync_defect(exec_id, r, case, result, bug_no, dstatus, zentao_url=''):
    auto = D.one('SELECT * FROM %s WHERE exec_id=?' % D.t('qt_defects'), (exec_id,))
    want = result in ('fail', 'blocked') and bool(bug_no)
    if not want:
        if auto and auto.get('created_by') == '自动':
            D.run('UPDATE %s SET status="已解决", updated_at=? WHERE id=?' % D.t('qt_defects'), (D.now(), auto['id']))
        D.clear_mutes_for_exec(exec_id)
        return
    url = zentao_url if re.match(r'^https?://', zentao_url or '') else (
        bug_no if re.match(r'^https?://', bug_no or '') else '')
    if not auto and D.defect_is_muted(r['campaign_id'], bug_no, exec_id):
        return
    if auto:
        D.run('UPDATE %s SET bug_no=?, description="", zentao_url=?, status=?, case_id=?, requirement_id=?, updated_at=? WHERE id=?'
              % D.t('qt_defects'),
              (bug_no, url, dstatus, case['id'], case['requirement_id'] or 0, D.now(), auto['id']))
    else:
        D.run('INSERT INTO %s(campaign_id, round_id, requirement_id, case_id, point_id, bug_no, description, zentao_url, status, '
              'exec_id, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,"",?,?,?,"自动",?,?)' % D.t('qt_defects'),
              (r['campaign_id'], r['id'], case['requirement_id'] or 0, case['id'], case['point_id'] or 0,
               bug_no, url, dstatus, exec_id, D.now(), D.now()))


@blueprint.route('/rounds/<int:rid>/exec/bulk', methods=['POST'])
def exec_bulk(rid):
    r = _round_or_404(rid)
    if not r or not D.can_edit_round(r) or r['status'] in ('已完成', '已归档'):
        return _deny('迭代已完成或已归档，先改回「测试中」再批量执行')
    result = (request.form.get('result') or 'pass').strip()
    if result not in D.RESULTS:
        flash('结果不合法', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='exec'))
    selected = [int(x) for x in request.form.getlist('ids') if x.isdigit()]
    if selected:
        allowed = set(D.effective_case_ids(rid))
        case_ids = [cid for cid in selected if cid in allowed]
        if not case_ids:
            flash('所选用例不在本迭代范围内，未执行批量操作', 'error')
            return redirect(url_for('dept_testing.round_detail', rid=rid, tab='exec'))
    elif request.form.get('all') == '1':
        case_ids = D.effective_case_ids(rid)
    else:
        flash('请先勾选用例，或使用「按筛选全部标记」', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='exec'))
    n = 0
    for cid in case_ids:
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
        if selected:
            marks = ','.join('?' * len(case_ids))
            exec_where = ('SELECT id FROM %s WHERE round_id=? AND case_id IN (%s)'
                          % (D.t('qt_executions'), marks))
            exec_args = tuple([rid] + case_ids)
            D.run('UPDATE %s SET status="已解决", updated_at=? WHERE created_by="自动" AND exec_id IN (%s)'
                  % (D.t('qt_defects'), exec_where), tuple([D.now()] + list(exec_args)))
            D.run('DELETE FROM %s WHERE exec_id IN (%s)' % (D.t('qt_defect_mutes'), exec_where), exec_args)
        else:
            D.run('UPDATE %s SET status="已解决", updated_at=? WHERE round_id=? AND created_by="自动"'
                  % D.t('qt_defects'), (D.now(), rid))
            D.run('DELETE FROM %s WHERE exec_id IN (SELECT id FROM %s WHERE round_id=?)'
                  % (D.t('qt_defect_mutes'), D.t('qt_executions')), (rid,))
    D.recompute_round_status(rid)
    D.sync_round(rid)
    flash('已把 %d 条用例批量标记为「%s」' % (n, D.RESULT_LABEL[result]), 'success')
    return redirect(url_for('dept_testing.round_detail', rid=rid, tab='exec'))


def _change_case_scope(rid, case_id, mode):
    """单条用例加入 / 移出本迭代；返回是否成功。调用方已完成权限校验。"""
    if mode == 'include':
        D.run('DELETE FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_iter_exclusions'), (rid, case_id))
        D.run('INSERT OR IGNORE INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
              % D.t('qt_iter_cases'), (rid, case_id, D.now()))
    else:
        D.run('INSERT OR IGNORE INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
              % D.t('qt_iter_exclusions'), (rid, case_id, D.now()))
    return True


@blueprint.route('/rounds/<int:rid>/cases/bulk', methods=['POST'])
def round_cases_bulk(rid):
    r = _round_or_404(rid)
    if not r or not D.can_edit_round(r) or r['status'] in ('已完成', '已归档'):
        return _deny('迭代已完成或已归档，先改回「测试中」再调整用例范围')
    mode = (request.form.get('mode') or 'include').strip()
    if mode not in ('include', 'exclude'):
        mode = 'include'
    ids = [int(x) for x in request.form.getlist('ids') if x.isdigit()]
    if not ids:
        flash('请先勾选用例', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='scope'))
    valid = {x['id'] for x in D.q('SELECT id FROM %s WHERE campaign_id=? AND deleted_at IS NULL'
                                  % D.t('qt_cases'), (r['campaign_id'],))}
    done = 0
    for cid in ids:
        if cid in valid:
            _change_case_scope(rid, cid, mode)
            done += 1
    D.sync_round(rid)
    flash('已%s %d 条用例%s' % ('增补' if mode == 'include' else '移出', done,
                                '' if done == len(ids) else '，%d 条不属于本任务已跳过' % (len(ids) - done)), 'success')
    return redirect(url_for('dept_testing.round_detail', rid=rid, tab='scope'))


@blueprint.route('/rounds/<int:rid>/cases/<int:case_id>/toggle', methods=['POST'])
def case_toggle(rid, case_id):
    r = _round_or_404(rid)
    if not r or not D.can_edit_round(r) or r['status'] in ('已完成', '已归档'):
        return _deny('迭代已完成或已归档，先改回「测试中」再调整用例范围')
    mode = (request.form.get('mode') or 'exclude').strip()
    case = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL'
                 % D.t('qt_cases'), (case_id, r['campaign_id']))
    if not case:
        return _deny('用例不在本任务内')
    _change_case_scope(rid, case_id, mode)
    D.sync_round(rid)
    return redirect(url_for('dept_testing.round_detail', rid=rid, tab='scope'))


@blueprint.route('/rounds/<int:rid>/reqs/<int:req_id>/toggle', methods=['POST'])
def req_toggle(rid, req_id):
    r = _round_or_404(rid)
    if not r or not D.can_edit_round(r) or r['status'] in ('已完成', '已归档'):
        return _deny('迭代已完成或已归档，先改回「测试中」再调整需求范围')
    # 任务自建需求，或公共资产库里被本迭代引用的共享需求
    req = D.one('SELECT * FROM %s WHERE id=? AND (campaign_id=? OR campaign_id=0) AND deleted_at IS NULL'
                % D.t('qt_requirements'), (req_id, r['campaign_id']))
    if not req:
        return _deny('需求不在本任务内，也不在公共资产库')
    exists = D.one('SELECT id FROM %s WHERE round_id=? AND requirement_id=?' % D.t('qt_iter_reqs'), (rid, req_id))
    if exists:
        D.run('DELETE FROM %s WHERE id=?' % D.t('qt_iter_reqs'), (exists['id'],))
    else:
        D.run('INSERT OR IGNORE INTO %s(round_id, requirement_id, covered, updated_at) VALUES (?,?,1,?)'
              % D.t('qt_iter_reqs'), (rid, req_id, D.now()))
    D.sync_round(rid)
    return redirect(url_for('dept_testing.round_detail', rid=rid, tab='scope'))


def _wants_ajax():
    return request.headers.get('X-BOS-AJAX') == '1' or request.form.get('ajax') == '1'


def _exec_attach_html(rid, case_id, next_url=''):
    """用例执行证据块：上传/删除后只换这一格，不整页重载。"""
    e = D.one('SELECT * FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_executions'), (rid, case_id))
    if not e:
        return ''
    atts = D.q('SELECT * FROM %s WHERE exec_id=? ORDER BY id DESC' % D.t('qt_exec_attachments'), (e['id'],))
    r = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_rounds'), (rid,))
    c = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_campaigns'), (r['campaign_id'],)) if r else None
    can_edit = bool(r and c and D.can_edit_round(r) and r['status'] not in ('已完成', '已归档'))
    return render_template('_exec_attach_block.html', exec_id=e['id'], case_id=case_id, rid=rid,
                           atts=atts, can_edit=can_edit,
                           next_url=next_url or request.form.get('next') or '')


@blueprint.route('/rounds/<int:rid>/attachments', methods=['POST'])
def attachment_upload(rid):
    r = _round_or_404(rid)
    if not r or not D.can_edit_round(r) or r['status'] in ('已完成', '已归档'):
        return _deny('迭代已完成或已归档，先改回「测试中」再上传附件')
    case_id = _as_int(request.form.get('case_id') or 0)
    files = [f for f in (request.files.getlist('file') + request.files.getlist('files')) if f and f.filename]
    ajax = _wants_ajax()
    if not files:
        if ajax:
            return jsonify(ok=False, msg='请先选择要上传的文件', level='error')
        flash('请选择文件', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='exec'))
    e = D.one('SELECT * FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_executions'), (rid, case_id))
    if not e:
        if ajax:
            return jsonify(ok=False, msg='请先保存这条用例的执行结果，再上传证据', level='error')
        flash('请先保存这条用例的执行结果，再上传证明', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='exec'))
    case = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_cases'), (case_id,)) or {}
    folder = os.path.join(_upload_root(), str(rid), str(e['id']))
    os.makedirs(folder, exist_ok=True)
    seq = D.scalar('SELECT COUNT(*) FROM %s WHERE exec_id=?' % D.t('qt_exec_attachments'), (e['id'],))
    base = (('%s-%s' % (case.get('code') or '', case.get('title') or ''))[:40] or '用例').replace('/', '_').replace('\\', '_')
    saved = skipped = 0
    for fs in files:
        if _size(fs) > 30 * 1024 * 1024:
            skipped += 1
            continue
        seq += 1
        ext = os.path.splitext(fs.filename)[1][:12]
        stored = '%s_%s%s' % (datetime.now().strftime('%Y%m%d%H%M%S'), seq, ext)
        path = os.path.join(folder, stored)
        fs.save(path)
        D.run('INSERT INTO %s(exec_id, file_name, original_name, stored_name, size, created_at) VALUES (?,?,?,?,?,?)'
              % D.t('qt_exec_attachments'),
              (e['id'], fs.filename, '%s-结果证明_%d%s' % (base, seq, ext), stored,
               os.path.getsize(path), D.now()))
        saved += 1
    msg = '附件已上传 %d 个%s' % (saved, ('，%d 个超过 30MB 已跳过' % skipped) if skipped else '')
    if ajax:
        return jsonify(ok=bool(saved), msg=msg if saved else '没有可上传的文件',
                       level='success' if saved else 'error',
                       html=_exec_attach_html(rid, case_id))
    flash(msg, 'success')
    if (request.form.get('next') or '').strip():
        return _next_url(url_for('dept_testing.round_detail', rid=rid, tab='exec'))
    return redirect(url_for('dept_testing.round_detail', rid=rid, tab='exec'))


@blueprint.route('/attachments/<int:aid>/delete', methods=['POST'])
def attachment_delete(aid):
    a = D.one('SELECT a.*, e.round_id, rd.campaign_id, rd.status AS round_status FROM %s a '
              'JOIN %s e ON e.id=a.exec_id JOIN %s rd ON rd.id=e.round_id WHERE a.id=?'
              % (D.t('qt_exec_attachments'), D.t('qt_executions'), D.t('qt_rounds')), (aid,))
    if not a:
        flash('附件不存在', 'error')
        return redirect(request.referrer or url_for('dept_testing.index'))
    c = _campaign_or_404(a['campaign_id'])
    if not c or not D.can_edit(c) or a['round_status'] in ('已完成', '已归档'):
        return _deny('迭代已完成/已归档或无权修改，不能删除附件')
    for path in (os.path.join(_upload_root(), str(a['round_id']), str(a['exec_id']), a['stored_name']),
                 os.path.join(_legacy_upload_root(), str(a['round_id']), str(a['exec_id']), a['stored_name'])):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
    D.run('DELETE FROM %s WHERE id=?' % D.t('qt_exec_attachments'), (aid,))
    if _wants_ajax():
        case_id = _as_int(request.form.get('case_id') or 0)
        if not case_id:
            case_id = D.scalar('SELECT case_id FROM %s WHERE id=?' % D.t('qt_executions'), (a['exec_id'],), 0)
        return jsonify(ok=True, msg='证据已删除', level='success',
                       html=_exec_attach_html(a['round_id'], case_id))
    flash('附件已删除', 'success')
    if (request.form.get('next') or '').strip():
        return _next_url(url_for('dept_testing.round_detail', rid=a['round_id'], tab='exec'))
    return redirect(request.referrer or url_for('dept_testing.round_detail', rid=a['round_id'], tab='exec'))


@blueprint.route('/attachments/<int:aid>')
def attachment_download(aid):
    a = D.one('SELECT a.*, e.round_id FROM %s a JOIN %s e ON e.id=a.exec_id WHERE a.id=?'
              % (D.t('qt_exec_attachments'), D.t('qt_executions')), (aid,))
    if not a:
        flash('附件不存在', 'error')
        return redirect(url_for('dept_testing.index'))
    path = os.path.join(_upload_root(), str(a['round_id']), str(a['exec_id']), a['stored_name'])
    if not os.path.exists(path):
        legacy = os.path.join(_legacy_upload_root(), str(a['round_id']), str(a['exec_id']), a['stored_name'])
        if os.path.exists(legacy):
            path = legacy
    if not os.path.exists(path):
        flash('附件文件已丢失', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=a['round_id'], tab='exec'))
    return send_file(path, as_attachment=True, download_name=a['original_name'] or a['stored_name'])


# ==================== 报告 ====================
@blueprint.route('/rounds/<int:rid>/reports', methods=['POST'])
def report_add(rid):
    r = _round_or_404(rid)
    if not r or not D.can_edit_round(r):
        return _deny()
    url = (request.form.get('url') or '').strip()
    title = (request.form.get('title') or '').strip() or '第 %d 份测试报告' % (
        D.scalar('SELECT COUNT(*) FROM %s WHERE round_id=?' % D.t('qt_reports'), (rid,)) + 1)
    if not url:
        flash('请填写报告链接', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='reports'))
    if not re.match(r'^https?://', url):
        flash('报告链接必须以 http:// 或 https:// 开头', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='reports'))
    D.run('INSERT INTO %s(round_id, title, url, uploaded_by, uploaded_at) VALUES (?,?,?,?,?)' % D.t('qt_reports'),
          (rid, title, url, D.my_name(), D.now()))
    D.run('UPDATE %s SET report_url=? WHERE id=?' % D.t('qt_rounds'), (url, rid))
    D.sync_round(rid)
    flash('报告链接已登记', 'success')
    return redirect(url_for('dept_testing.round_detail', rid=rid, tab='reports'))


@blueprint.route('/rounds/<int:rid>/reports/<int:report_id>/delete', methods=['POST'])
def report_delete(rid, report_id):
    r = _round_or_404(rid)
    if not r or not D.can_edit_round(r):
        return _deny()
    if (r.get('status') or '') in ('已完成', '已归档'):
        flash('这个迭代已完成，测试报告是发布证据，不能删除。'
              '如需修订，请在回归轮重新生成报告，原报告保留。', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='reports'))
    rp = D.one('SELECT * FROM %s WHERE id=? AND round_id=?' % D.t('qt_reports'), (report_id, rid))
    if rp and (rp.get('url') or '').startswith('local:'):
        path = os.path.join(_report_dir(), os.path.basename(rp['url'][6:]))
        if os.path.exists(path):
            os.remove(path)
    D.run('DELETE FROM %s WHERE id=? AND round_id=?' % D.t('qt_reports'), (report_id, rid))
    flash('报告已删除', 'success')
    return redirect(url_for('dept_testing.round_detail', rid=rid, tab='reports'))


@blueprint.route('/rounds/<int:rid>/report-parse', methods=['POST'])
def report_parse(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('dept_testing.index'))
    if not D.can_edit_round(r):
        return _deny()
    fs = request.files.get('file')
    if not fs or not fs.filename:
        flash('请选择测试报告文件（junit xml / pytest json / robot xml / docx / xlsx）', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='reports'))
    data = fs.read()
    if len(data) > 30 * 1024 * 1024:
        flash('报告文件不能超过 30MB', 'error')
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='reports'))
    fmt, rows = _excel().parse_report(fs.filename, data)
    case_ids = D.effective_case_ids(rid)
    cases = []
    if case_ids:
        marks = ','.join('?' * len(case_ids))
        cases = D.q('SELECT id, code, ref_code, title FROM %s WHERE id IN (%s) AND deleted_at IS NULL'
                    % (D.t('qt_cases'), marks), tuple(case_ids))
    matched = _excel().match_cases(rows, cases)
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
    if not r or not D.can_edit_round(r):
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
    return redirect(url_for('dept_testing.round_detail', rid=rid, tab='exec'))


# ==================== 需求 / 测试点 / 用例 ====================
@blueprint.route('/campaigns/<int:cid>/requirements/new', methods=['POST'])
def requirement_new(cid):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    title = (request.form.get('title') or '').strip()
    if not title:
        flash('需求标题必填', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='reqs'))
    missing = _missing_req_field(request.form)
    if missing:
        flash('%s必填，请用下拉选项选择' % missing, 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='reqs'))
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
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='reqs'))


@blueprint.route('/campaigns/<int:cid>/requirements/<int:req_id>/update', methods=['POST'])
def requirement_update(cid, req_id):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    f = request.form
    if not (f.get('title') or '').strip():
        flash('需求标题不能为空', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='reqs'))
    missing = _missing_req_field(f)
    if missing:
        flash('%s必填，请用下拉选项选择' % missing, 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='reqs'))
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
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='reqs'))


@blueprint.route('/campaigns/<int:cid>/<kind>/<int:item_id>/delete', methods=['POST'])
def item_delete(cid, kind, item_id):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    table = {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}.get(kind)
    if not table:
        flash('对象类型不合法', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid))
    row = D.one('SELECT * FROM %s WHERE id=?' % D.t(table), (item_id,))
    if not row:
        flash('对象不存在', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid))
    if (row.get('campaign_id') or 0) == 0:
        rids = [x['id'] for x in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,))]
        if kind == 'requirement':
            for rid in rids:
                D.run('DELETE FROM %s WHERE round_id=? AND requirement_id=?' % D.t('qt_iter_reqs'), (rid, item_id))
                D.run('DELETE FROM %s WHERE round_id=? AND case_id IN (SELECT id FROM %s WHERE requirement_id=?)'
                      % (D.t('qt_iter_cases'), D.t('qt_cases')), (rid, item_id))
                for tr in D.q('SELECT id, new_feature_req_ids, basic_feature_req_ids FROM %s WHERE round_id=?'
                              % D.t('qt_transfers'), (rid,)):
                    for col in ('new_feature_req_ids', 'basic_feature_req_ids'):
                        ids = [int(x) for x in D.jloads(tr.get(col), []) if str(x).isdigit()]
                        if item_id in ids:
                            ids = [x for x in ids if x != item_id]
                            D.run('UPDATE %s SET %s=? WHERE id=?' % (D.t('qt_transfers'), col),
                                  (json.dumps(ids), tr['id']))
            flash('已把共享需求移出本任务范围；公共资产库中的原资产保留', 'success')
        elif kind == 'case':
            for rid in rids:
                D.run('DELETE FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_iter_cases'), (rid, item_id))
            flash('已把共享用例移出本任务范围；公共资产库中的原资产保留', 'success')
        else:
            flash('共享测试点通过需求范围引用，不能单独移出；请到公共资产库删除或在需求下调整', 'warning')
            return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='points'))
        for rid in rids:
            D.sync_round(rid)
        return redirect(url_for('dept_testing.campaign_detail', cid=cid,
                                tab={'requirement': 'reqs', 'point': 'points', 'case': 'cases'}[kind]))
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
    return redirect(url_for('dept_testing.campaign_detail', cid=cid,
                            tab={'requirement': 'reqs', 'point': 'points', 'case': 'cases'}[kind]))


def _reassign_case_code_if_conflict(cid, item_id):
    """恢复用例前校验编号；若同编号已被在用用例占用，自动重新授予编号。"""
    row = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_cases'), (item_id,))
    if not row:
        return ''
    old_code = (row.get('code') or '').strip()
    if not old_code:
        return ''
    dup = D.one('SELECT id,code,title FROM %s WHERE code=? AND id<>? AND deleted_at IS NULL AND status="active"' % D.t('qt_cases'),
                (old_code, int(item_id)))
    if not dup:
        return ''
    new_code = D.next_code('case')
    D.run('UPDATE %s SET code=?, updated_at=? WHERE id=?' % D.t('qt_cases'), (new_code, D.now(), int(item_id)))
    flash('原编号 %s 已被其他用例占用，恢复时自动重新授予为 %s' % (old_code, new_code), 'warning')
    return new_code


@blueprint.route('/campaigns/<int:cid>/<kind>/<int:item_id>/restore', methods=['POST'])
def item_restore(cid, kind, item_id):
    table = {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}.get(kind)
    if not table:
        return redirect(url_for('dept_testing.library_trash'))
    if cid == 0:
        if not D.can_edit_library():
            return _deny('只有被授权的用例库维护人可以操作')
        before = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=0' % D.t(table), (item_id,))
        D.run('UPDATE %s SET deleted_at=NULL, deleted_by="" WHERE id=? AND campaign_id=0' % D.t(table), (item_id,))
        if kind == 'case':
            _reassign_case_code_if_conflict(0, item_id)
            D.run('UPDATE %s SET status="active", updated_at=? WHERE id=? AND campaign_id=0' % D.t(table), (D.now(), item_id))
        after = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=0' % D.t(table), (item_id,))
        D.audit_library(kind, item_id, 'restore', before=before, after=after,
                        reason='回收站恢复公共用例资产')
        flash('共享资产已恢复', 'success')
        return redirect(url_for('dept_testing.library_trash', campaign='0'))
    c = _campaign_or_404(cid)
    if not c or not (D.can_edit(c) or D.can_edit_library()):
        return _deny()
    before = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=?' % D.t(table), (item_id, cid))
    D.run('UPDATE %s SET deleted_at=NULL, deleted_by="" WHERE id=? AND campaign_id=?' % D.t(table), (item_id, cid))
    if kind == 'case':
        _reassign_case_code_if_conflict(cid, item_id)
        D.run('UPDATE %s SET status="active", updated_at=? WHERE id=? AND campaign_id=?' % D.t(table), (D.now(), item_id, cid))
    after = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=?' % D.t(table), (item_id, cid))
    D.audit_library(kind, item_id, 'restore', before=before, after=after,
                    reason='回收站恢复任务内测试资产')
    for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)):
        D.sync_round(r['id'])
    flash('已恢复；如果它原来关联了测试点或用例，需要到回收站逐个恢复', 'success')
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='trash'))


@blueprint.route('/campaigns/<int:cid>/points/new', methods=['POST'])
def point_new(cid):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    title = (request.form.get('title') or '').strip()
    if not title:
        flash('测试点描述必填', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='points'))
    req_id = _as_int(request.form.get('requirement_id') or 0)
    if req_id and req_id not in _task_req_ids(cid):
        flash('关联需求不在本任务范围内', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='points'))
    D.run('INSERT INTO %s(campaign_id, code, requirement_id, title, design_method, expected, created_at, updated_at) '
          'VALUES (?,?,?,?,?,?,?,?)' % D.t('qt_points'),
          (cid, D.next_code('point'), req_id, title,
           (request.form.get('design_method') or '').strip(), (request.form.get('expected') or '').strip(),
           D.now(), D.now()))
    _sync_campaign(cid)
    flash('测试点已新增', 'success')
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='points'))


@blueprint.route('/campaigns/<int:cid>/points/<int:point_id>/update', methods=['POST'])
def point_update(cid, point_id):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    point = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL'
                  % D.t('qt_points'), (point_id, cid))
    if not point:
        return _deny('测试点不存在')
    title = (request.form.get('title') or '').strip()
    if not title:
        flash('测试点描述必填', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='points'))
    req_id = _as_int(request.form.get('requirement_id') or 0)
    if req_id and req_id not in _task_req_ids(cid):
        flash('关联需求不在本任务范围内', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='points'))
    D.run('UPDATE %s SET requirement_id=?, title=?, design_method=?, expected=?, updated_at=? '
          'WHERE id=? AND campaign_id=?' % D.t('qt_points'),
          (req_id, title, (request.form.get('design_method') or '').strip(),
           (request.form.get('expected') or '').strip(), D.now(), point_id, cid))
    _sync_campaign(cid)
    flash('测试点已更新', 'success')
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='points'))


@blueprint.route('/campaigns/<int:cid>/cases/new', methods=['POST'])
def case_new(cid):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    title = (request.form.get('title') or '').strip()
    if not title:
        flash('用例标题必填', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='cases'))
    req_id = _as_int(request.form.get('requirement_id') or 0)
    point_id = _as_int(request.form.get('point_id') or 0)
    if req_id and req_id not in _task_req_ids(cid):
        flash('关联需求不在本任务范围内', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='cases'))
    point = D.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % D.t('qt_points'), (point_id,)) if point_id else None
    if point_id and point_id not in _task_point_ids(cid):
        flash('关联测试点不在本任务范围内', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='cases'))
    if point and req_id and point.get('requirement_id') and int(point['requirement_id']) != req_id:
        flash('测试点不属于所选需求，请让两者保持一致', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='cases'))
    new_id = D.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, case_type, test_env, '
          'precondition, steps, expected, review_status, created_at, updated_at) '
          'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,"draft",?,?)' % D.t('qt_cases'),
          (cid, D.next_code('case'), (request.form.get('ref_code') or '').strip(), title, req_id,
           point_id, (request.form.get('priority') or '中').strip(),
           (request.form.get('case_type') or '').strip(), (request.form.get('test_env') or '').strip(),
           (request.form.get('precondition') or '').strip(), (request.form.get('steps') or '').strip(),
           (request.form.get('expected') or '').strip(), D.now(), D.now()))
    D.audit_library('case', new_id, 'create', after=D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_cases'), (new_id,)),
                    reason='任务用例新增')
    _sync_campaign(cid)
    flash('用例已新增', 'success')
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='cases'))


@blueprint.route('/campaigns/<int:cid>/cases/<int:case_id>/update', methods=['POST'])
def case_update(cid, case_id):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    f = request.form
    if not (f.get('title') or '').strip():
        flash('用例标题不能为空', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='cases'))
    req_id = _as_int(f.get('requirement_id') or 0)
    point_id = _as_int(f.get('point_id') or 0)
    if req_id and req_id not in _task_req_ids(cid):
        return _deny('关联需求不在本任务范围内')
    point = D.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % D.t('qt_points'), (point_id,)) if point_id else None
    if point_id and point_id not in _task_point_ids(cid):
        return _deny('关联测试点不在本任务范围内')
    if point and req_id and point.get('requirement_id') and int(point['requirement_id']) != req_id:
        return _deny('测试点不属于所选需求，请让两者保持一致')
    before = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=?' % D.t('qt_cases'), (case_id, cid))
    D.run('UPDATE %s SET title=?, ref_code=?, requirement_id=?, point_id=?, priority=?, case_type=?, test_env=?, '
          'precondition=?, steps=?, expected=?, updated_at=? WHERE id=? AND campaign_id=?' % D.t('qt_cases'),
          ((f.get('title') or '').strip(), (f.get('ref_code') or '').strip(), req_id,
           point_id, (f.get('priority') or '中').strip(), (f.get('case_type') or '').strip(),
           (f.get('test_env') or '').strip(), (f.get('precondition') or '').strip(), (f.get('steps') or '').strip(),
           (f.get('expected') or '').strip(), D.now(), case_id, cid))
    D.audit_library('case', case_id, 'update', before=before,
                    after=D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_cases'), (case_id,)),
                    reason='任务用例编辑')
    _sync_campaign(cid)
    flash('用例已更新', 'success')
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='cases'))


def _platform_users():
    """v17.11.6.0：一页里被调用 5 次的全员名单，按请求缓存一次。"""
    def _load():
        from app import get_db as main_db
        try:
            return [dict(r) for r in main_db().execute(
                'SELECT username, display_name, department FROM users WHERE is_active=1 AND COALESCE(deleted,0)=0 ORDER BY id').fetchall()]
        except Exception:
            return []
    return D.memo(('platform_users',), _load)


def _user_label(username, users=None):
    for u in (users or []):
        if u.get('username') == username:
            return u.get('display_name') or username
    return username


@blueprint.route('/campaigns/<int:cid>/cases/<int:case_id>/review', methods=['GET'])
def case_review_page(cid, case_id):
    # v17.9.38：公共用例库（campaign_id=0）的会签走同一页面，不再被 campaign 校验挡掉
    lib_mode = (cid == 0)
    if lib_mode:
        c = {'id': 0, 'name': '公共用例库', 'product_code': '', 'target_version': ''}
        case = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=0 AND deleted_at IS NULL'
                     % D.t('qt_cases'), (case_id,))
        if case:
            c['product_code'] = case.get('product_code') or ''
    else:
        c = _campaign_or_404(cid)
        if not c:
            return redirect(url_for('dept_testing.campaigns'))
        case = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL'
                     % D.t('qt_cases'), (case_id, cid))
    if not case:
        flash('用例不存在', 'error')
        if lib_mode:
            return redirect(url_for('dept_testing.assets'))
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='cases'))
    users = _platform_users()
    reviewer_rows = D.q('SELECT * FROM %s WHERE case_id=? ORDER BY id' % D.t('qt_case_reviewers'), (case_id,))
    for r in reviewer_rows:
        r['display'] = _user_label(r.get('reviewer'), users)
    logs = D.q('SELECT * FROM %s WHERE case_id=? ORDER BY id DESC' % D.t('qt_case_review_logs'), (case_id,))
    for x in logs:
        x['display'] = _user_label(x.get('operator'), users)
    me = D.me()
    my_row = next((r for r in reviewer_rows if r['reviewer'] == me and r['decision'] == 'pending'), None)
    is_admin = D.is_admin()
    return render_template('qt_case_review.html', **_ctx(page='assets' if lib_mode else 'campaigns',
                                                        c=c, case=case, users=users, library=lib_mode,
                                                        reviewers=reviewer_rows, logs=logs,
                                                        my_row=my_row, is_admin=is_admin,
                                                        can_edit=(D.can_edit_library() if lib_mode
                                                                  else D.can_edit(c))))


@blueprint.route('/campaigns/<int:cid>/cases/<int:case_id>/review', methods=['POST'])
def case_review(cid, case_id):
    lib_mode = (cid == 0)
    if lib_mode:
        c = {'id': 0, 'name': '公共用例库'}
    else:
        c = _campaign_or_404(cid)
        if not c:
            return _deny('任务不存在')
    action = (request.form.get('action') or '').strip()
    # 被指派的评审人即使不是任务成员，也可以完成自己的会签
    assigned = action in ('approve', 'reject') and D.one(
        'SELECT 1 FROM %s WHERE case_id=? AND reviewer=? AND decision="pending"'
        % D.t('qt_case_reviewers'), (case_id, D.me()))
    allowed_edit = D.can_edit_library() if lib_mode else D.can_edit(c)
    if not allowed_edit and not assigned:
        return _deny()
    if lib_mode:
        case = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=0 AND deleted_at IS NULL'
                     % D.t('qt_cases'), (case_id,))
    else:
        case = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL'
                     % D.t('qt_cases'), (case_id, cid))
    if not case:
        return _deny('用例不存在')
    remark = (request.form.get('remark') or '').strip()
    if action == 'submit':
        if (case.get('review_status') or 'draft') not in ('draft', 'rejected'):
            flash('该用例已定稿或正在评审，需先打回后才能重新提审', 'error')
            return redirect(url_for('dept_testing.case_review_page', cid=cid, case_id=case_id))
        reviewers = [x.strip() for x in request.form.getlist('reviewers') if x.strip()]
        # 去重，保持顺序
        reviewers = list(dict.fromkeys(reviewers))
        valid_users = {u['username'] for u in _platform_users()}
        reviewers = [x for x in reviewers if x in valid_users]
        if not reviewers:
            flash('请至少选择一名评审人', 'error')
            return redirect(url_for('dept_testing.case_review_page', cid=cid, case_id=case_id))
        if D.me() in reviewers:
            flash('不能把自己选为会签评审人，请选择其他同事', 'error')
            return redirect(url_for('dept_testing.case_review_page', cid=cid, case_id=case_id))
        D.run('DELETE FROM %s WHERE case_id=?' % D.t('qt_case_reviewers'), (case_id,))
        for rv in reviewers:
            D.run('INSERT INTO %s(case_id, reviewer, decision, remark, created_at) VALUES (?,?,?,?,?)'
                  % D.t('qt_case_reviewers'), (case_id, rv, 'pending', '', D.now()))
        D.run('UPDATE %s SET review_status=?, final_reviewed_at=NULL WHERE id=?%s'
              % (D.t('qt_cases'), '' if lib_mode else ' AND campaign_id=?'),
              (('reviewing', case_id) if lib_mode else ('reviewing', case_id, cid)))
        D.run('INSERT INTO %s(case_id, action, operator, remark, created_at) VALUES (?,?,?,?,?)'
              % D.t('qt_case_review_logs'), (case_id, 'submit', D.me(), remark, D.now()))
        flash('已提交 %d 人会签评审' % len(reviewers), 'success')
    elif action in ('approve', 'reject'):
        me = D.me()
        row = D.one('SELECT * FROM %s WHERE case_id=? AND reviewer=? AND decision="pending"'
                    % D.t('qt_case_reviewers'), (case_id, me))
        if not row and D.is_admin():
            row = D.one('SELECT * FROM %s WHERE case_id=? AND decision="pending" ORDER BY id LIMIT 1'
                        % D.t('qt_case_reviewers'), (case_id,))
        if not row:
            flash('当前账号不在待评审人列表，或已评审过', 'error')
            return redirect(url_for('dept_testing.case_review_page', cid=cid, case_id=case_id))
        decision = 'approved' if action == 'approve' else 'rejected'
        D.run('UPDATE %s SET decision=?, remark=?, reviewed_at=? WHERE id=?'
              % D.t('qt_case_reviewers'), (decision, remark, D.now(), row['id']))
        rows = D.q('SELECT decision FROM %s WHERE case_id=?' % D.t('qt_case_reviewers'), (case_id,))
        if any(x['decision'] == 'rejected' for x in rows):
            final = 'rejected'
        elif rows and all(x['decision'] == 'approved' for x in rows):
            final = 'approved'
        else:
            final = 'reviewing'
        D.run('UPDATE %s SET review_status=?, final_reviewed_at=? WHERE id=?%s'
              % (D.t('qt_cases'), '' if lib_mode else ' AND campaign_id=?'),
              ((final, D.now() if final != 'reviewing' else None, case_id) if lib_mode
               else (final, D.now() if final != 'reviewing' else None, case_id, cid)))
        D.run('INSERT INTO %s(case_id, action, operator, remark, created_at) VALUES (?,?,?,?,?)'
              % D.t('qt_case_review_logs'), (case_id, action, me, remark, D.now()))
        flash({'approved': '评审通过，用例已定稿', 'rejected': '已打回，等待修改后重新提审',
               'reviewing': '评审意见已记录，等待其他评审人'}[final], 'success')
    else:
        flash('评审动作不合法', 'error')
    return redirect(url_for('dept_testing.case_review_page', cid=cid, case_id=case_id))


# ==================== 导入导出 ====================
@blueprint.route('/template/<kind>.xlsx')
def template(kind):
    if kind not in ('requirements', 'test-points', 'req-points', 'test-cases'):
        flash('模板类型不合法', 'error')
        return redirect(url_for('dept_testing.index'))
    data = _excel().build_template(kind)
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
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='imports'))
    data = fs.read()
    if len(data) > 30 * 1024 * 1024:
        flash('导入文件不能超过 30MB', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='imports'))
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
            return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='imports'))
    except Exception as e:
        flash('解析失败：%s（请确认文件为 .xlsx 且首行是表头）' % e, 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='imports'))
    _import_log(cid, kind, stats)
    D.link_demand(cid)
    for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)):
        D.sync_round(r['id'])
    flash('导入完成：新增 %(created)d 条、更新 %(updated)d 条、跳过 %(skipped)d 条' % stats, 'success')
    tab = {'requirements': 'reqs', 'test-points': 'points', 'req-points': 'points', 'test-cases': 'cases'}[kind]
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab=tab))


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
    for item in _excel().parse_requirements(data):
        if not (item.get('code') or item.get('title')):
            skipped += 1
            continue
        _, is_new = _upsert_requirement(cid, item)
        created += 1 if is_new else 0
        updated += 0 if is_new else 1
    return {'created': created, 'updated': updated, 'skipped': skipped}


def _import_points(cid, data):
    created = updated = skipped = 0
    for item in _excel().parse_test_points(data):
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
    for item in _excel().parse_req_points(data):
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
    for item in _excel().parse_test_cases(data):
        title = (item.get('title') or '').strip()
        if not title:
            skipped += 1
            continue
        req_key = (item.get('requirement_title') or item.get('demand_no') or '').strip()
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
        return redirect(url_for('dept_testing.campaigns'))
    if kind == 'requirements':
        rows = D.q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NULL ORDER BY id' % D.t('qt_requirements'), (cid,))
        data = _excel().build_sheet(_excel().REQUIREMENT_COLUMNS,
                             [[r['code'], r['title'], r['description'], r['priority'], r['req_type'], r['module'],
                               r['acceptance'], r['source'], r['system_type']] for r in rows], '需求')
        name = '需求导出.xlsx'
    elif kind == 'req-points':
        rows = D.q('SELECT p.*, CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 THEN r.code ELSE r.demand_no END AS req_code, r.title AS req_title, r.description, r.acceptance, r.priority, '
                   'r.req_type, r.source, r.system_type, r.module, r.developer, r.tester FROM %s p LEFT JOIN %s r '
                   'ON r.id=p.requirement_id WHERE p.campaign_id=? AND p.deleted_at IS NULL ORDER BY p.requirement_id, p.id'
                   % (D.t('qt_points'), D.t('qt_requirements')), (cid,))
        data = _excel().build_sheet(_excel().REQ_POINT_COLUMNS,
                             [[r['req_code'], r['req_title'], r['description'] or '', r['acceptance'] or '', r['priority'] or '',
                               r['req_type'] or '', r['source'] or '', r['system_type'] or '', r['module'] or '',
                               r['developer'] or '', r['tester'] or '', r['code'], r['title'], r['design_method'] or '']
                              for r in rows], '需求与测试点')
        name = '需求与测试点导出.xlsx'
    elif kind == 'cases':
        rows = D.q('SELECT cs.*, r.title AS req_title, p.title AS point_title FROM %s cs LEFT JOIN %s r ON r.id=cs.requirement_id '
                   'LEFT JOIN %s p ON p.id=cs.point_id WHERE cs.campaign_id=? AND cs.deleted_at IS NULL ORDER BY cs.id'
                   % (D.t('qt_cases'), D.t('qt_requirements'), D.t('qt_points')), (cid,))
        data = _excel().build_sheet(_excel().CASE_COLUMNS,
                             [[r['code'], r['title'], r['req_title'] or '', r['point_title'] or '', r['priority'],
                               r['case_type'], r['test_env'], r['precondition'], r['steps'], r['expected'], r['ref_code']]
                              for r in rows], '用例')
        name = '用例导出.xlsx'
    else:
        flash('导出类型不合法', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid))
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@blueprint.route('/rounds/<int:rid>/export/executions')
def export_executions(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('dept_testing.index'))
    case_ids = D.effective_case_ids(rid)
    rows = []
    if case_ids:
        marks = ','.join('?' * len(case_ids))
        cases = D.q('SELECT cs.*, CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 THEN r.code ELSE r.demand_no END AS req_code, r.title AS req_title FROM %s cs LEFT JOIN %s r ON r.id=cs.requirement_id '
                    'WHERE cs.id IN (%s) ORDER BY cs.id' % (D.t('qt_cases'), D.t('qt_requirements'), marks), tuple(case_ids))
        execs = {x['case_id']: x for x in D.q('SELECT * FROM %s WHERE round_id=?' % D.t('qt_executions'), (rid,))}
        for c in cases:
            e = execs.get(c['id']) or {}
            rows.append([c['req_code'] or '', c['req_title'] or '', c['code'], c['title'], c['priority'],
                         D.RESULT_LABEL.get(e.get('result') or 'notrun', '未执行'),
                         e.get('executor') or '', e.get('exec_date') or '', (e.get('actual') or '')[:500],
                         e.get('bug_no') or '', e.get('remark') or ''])
    data = _excel().build_sheet(['需求编号', '需求标题', '用例编号', '用例标题', '优先级', '结果', '执行人', '执行日期', '实际结果', '缺陷', '备注'],
                         rows, '执行结果')
    name = '执行结果_%s_%s.xlsx' % (r['campaign'].get('product_code') or 'QT', (r['version_no'] or rid))
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ==================== 缺陷库 ====================
def _defect_no(d):
    did = d if isinstance(d, int) else (d.get('id') if d else 0)
    return 'BUG-%04d' % int(did or 0)


def _bug_options(cid):
    cid = int(cid or 0)
    if not cid:
        return {'rounds': [], 'reqs': [], 'points': [], 'cases': []}
    return {
        'rounds': D.q('SELECT id, name, version_no FROM %s WHERE campaign_id=? ORDER BY iteration_no, id'
                      % D.t('qt_rounds'), (cid,)),
        'reqs': D.q('SELECT id, code, title FROM %s WHERE campaign_id=? AND deleted_at IS NULL ORDER BY code, id'
                    % D.t('qt_requirements'), (cid,)),
        'points': D.q('SELECT id, code, title, requirement_id FROM %s WHERE campaign_id=? AND deleted_at IS NULL '
                      'ORDER BY requirement_id, id' % D.t('qt_points'), (cid,)),
        'cases': D.q('SELECT id, code, title, requirement_id, point_id FROM %s WHERE campaign_id=? AND deleted_at IS NULL '
                     'ORDER BY requirement_id, id' % D.t('qt_cases'), (cid,)),
    }


def _validate_bug_links(cid, rid, req_id, point_id, case_id):
    """校验并补全缺陷关联；返回 (cid, rid, req_id, point_id, case_id, error)。"""
    cid, rid = int(cid or 0), int(rid or 0)
    req_id, point_id, case_id = int(req_id or 0), int(point_id or 0), int(case_id or 0)
    case = None
    if rid:
        r = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_rounds'), (rid,))
        if not r:
            return cid, rid, req_id, point_id, case_id, '所属迭代不存在'
        if cid and r['campaign_id'] != cid:
            return cid, rid, req_id, point_id, case_id, '迭代不属于所选任务'
        cid = r['campaign_id']
    if case_id:
        case = D.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % D.t('qt_cases'), (case_id,))
        if not case:
            return cid, rid, req_id, point_id, case_id, '关联用例不存在'
        if cid and case['campaign_id'] != cid:
            return cid, rid, req_id, point_id, case_id, '用例不属于所选任务'
        cid = case['campaign_id']
        req_id = req_id or (case.get('requirement_id') or 0)
        point_id = point_id or (case.get('point_id') or 0)
    if req_id:
        req = D.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % D.t('qt_requirements'), (req_id,))
        if not req:
            return cid, rid, req_id, point_id, case_id, '关联需求不存在'
        if cid and req['campaign_id'] != cid:
            return cid, rid, req_id, point_id, case_id, '需求不属于所选任务'
        cid = req['campaign_id']
    if point_id:
        p = D.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % D.t('qt_points'), (point_id,))
        if not p:
            return cid, rid, req_id, point_id, case_id, '关联测试点不存在'
        if cid and p['campaign_id'] != cid:
            return cid, rid, req_id, point_id, case_id, '测试点不属于所选任务'
        cid = p['campaign_id']
        if not req_id:
            req_id = p.get('requirement_id') or 0
        elif p.get('requirement_id') and p['requirement_id'] != req_id:
            return cid, rid, req_id, point_id, case_id, '测试点不属于所选需求'
    if case:
        if req_id and case.get('requirement_id') and case['requirement_id'] != req_id:
            return cid, rid, req_id, point_id, case_id, '用例与所选需求不匹配'
        if point_id and case.get('point_id') and case['point_id'] != point_id:
            return cid, rid, req_id, point_id, case_id, '用例与所选测试点不匹配'
    return cid, rid, req_id, point_id, case_id, None


def _bug_exec_conflict(rid, case_id, exclude_bid=0):
    if not rid or not case_id:
        return None
    return D.one('SELECT d.id FROM %s d JOIN %s e ON e.id=d.exec_id WHERE e.round_id=? AND e.case_id=? AND d.id!=?'
                 % (D.t('qt_defects'), D.t('qt_executions')), (rid, case_id, int(exclude_bid or 0)))


def _ensure_bug_exec(rid, case_id, description, zentao_url, status, bug_no=''):
    """手工缺陷关联迭代+用例时，自动联动执行记录；返回 exec_id。"""
    if not rid or not case_id:
        return 0
    bug_no = bug_no or description
    remark = description + (('\n禅道：' + zentao_url) if zentao_url else '')
    e = D.one('SELECT * FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_executions'), (rid, case_id))
    if not e:
        D.run('INSERT INTO %s(round_id, case_id, result, executor, exec_date, defect_status, bug_no, remark, updated_at) '
              'VALUES (?,?,"fail",?,?,?,?,?,?)' % D.t('qt_executions'),
              (rid, case_id, D.my_name(), D.today(), status, bug_no, remark, D.now()))
        e = D.one('SELECT * FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_executions'), (rid, case_id))
    else:
        D.run('UPDATE %s SET bug_no=?, defect_status=?, remark=?, updated_at=? WHERE id=?'
              % D.t('qt_executions'), (bug_no, status, remark, D.now(), e['id']))
    if e:
        D.run('DELETE FROM %s WHERE exec_id=?' % D.t('qt_defect_mutes'), (e['id'],))
        return e['id']
    return 0


def _detach_bug_exec(b, exclude_id=None):
    D.mute_defect(b.get('campaign_id') or 0, (b.get('description') or '').strip(),
                  b.get('round_id') or 0, b.get('exec_id') or 0)
    if b.get('exec_id'):
        # 同一执行记录可能挂多条缺陷；只有当前缺陷是最后一条时才清空执行表上的缺陷摘要，
        # 否则删一条会把其它仍存在的缺陷编号/描述一起抹掉。
        others = D.one('SELECT id FROM %s WHERE exec_id=? AND id<>? AND COALESCE(description,"")<>"" LIMIT 1'
                       % D.t('qt_defects'), (b['exec_id'], exclude_id or b['id']))
        if not others:
            D.run('UPDATE %s SET bug_no="", defect_status="待修复", updated_at=? WHERE id=?'
                  % D.t('qt_executions'), (D.now(), b['exec_id']))


def _apply_bug_update(b, status, description, zentao_url, cid, rid, req_id, point_id, case_id, links_changed):
    """更新一条缺陷，并在关联迭代+用例时同步执行记录。返回错误文本或空串。"""
    cid, rid, req_id, point_id, case_id, err = _validate_bug_links(cid, rid, req_id, point_id, case_id)
    if err:
        return err
    if cid:
        camp = _campaign_or_404(cid)
        if not camp:
            return '所属任务不存在'
        ok = D.can_edit(camp)
        if not ok and rid:
            rr = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_rounds'), (rid,))
            ok = bool(rr and D.can_edit_round(rr))
        if not ok:
            return '只能修改自己有编辑权限的任务/迭代下的缺陷'
    conflict = _bug_exec_conflict(rid, case_id, b['id'])
    if conflict:
        return '该用例在此迭代已有缺陷记录（BUG-%04d），请直接编辑那一条' % conflict['id']
    old_rid, old_case = int(b.get('round_id') or 0), int(b.get('case_id') or 0)
    exec_id = b.get('exec_id') or 0
    if exec_id and ((rid, case_id) != (old_rid, old_case) or not (rid and case_id)):
        _detach_bug_exec(b, exclude_id=b['id'])
        exec_id = 0
    if rid and case_id:
        exec_id = _ensure_bug_exec(rid, case_id, description, zentao_url, status, _defect_no(b['id']))
    D.run('UPDATE %s SET campaign_id=?, round_id=?, requirement_id=?, point_id=?, case_id=?, description=?, '
          'zentao_url=?, status=?, exec_id=?, updated_at=? WHERE id=?'
          % D.t('qt_defects'),
          (cid, rid, req_id, point_id, case_id, description, zentao_url, status, exec_id, D.now(), b['id']))
    for rid_ in {old_rid, rid}:
        if rid_:
            D.sync_round(rid_)
    return ''


@blueprint.route('/bugs')
def bugs():
    return redirect(url_for('dept_testing.defects'))
    cid = request.args.get('campaign') or ''
    rid_filter = request.args.get('round') or ''
    status = request.args.get('status') or ''
    q = (request.args.get('q') or '').strip()
    edit_id = request.args.get('edit') or ''
    try:
        page = max(_as_int(request.args.get('page') or 1), 1)
    except (TypeError, ValueError):
        page = 1
    per = 50
    base = ('FROM %s d LEFT JOIN %s c ON c.id=d.campaign_id LEFT JOIN %s cs ON cs.id=d.case_id '
            'LEFT JOIN %s r ON r.id=d.requirement_id LEFT JOIN %s p ON p.id=d.point_id '
            'LEFT JOIN %s rd ON rd.id=d.round_id LEFT JOIN %s e ON e.id=d.exec_id WHERE 1=1'
            % (D.t('qt_defects'), D.t('qt_campaigns'), D.t('qt_cases'), D.t('qt_requirements'),
               D.t('qt_points'), D.t('qt_rounds'), D.t('qt_executions')))
    args = []
    if cid:
        base += ' AND d.campaign_id=?'
        args.append(cid)
    if rid_filter:
        base += ' AND d.round_id=?'
        args.append(rid_filter)
    if status:
        base += ' AND d.status=?'
        args.append(status)
    if q:
        _qc, _qa = listkit.like_any(q, ['d.description', "COALESCE(d.bug_no,'')", 'd.zentao_url',
                                        'cs.title', 'cs.code', 'r.title'])
        base += (' AND ' + _qc)
        args += _qa
    total = D.scalar('SELECT COUNT(*) ' + base, args)
    pages = max((total + per - 1) // per, 1)
    page = min(page, pages)
    rows = D.q('SELECT d.*, c.name AS campaign_name, cs.title AS case_title, cs.code AS case_code, '
               'r.title AS req_title, CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 THEN r.code ELSE r.demand_no END AS req_code, p.title AS point_title, p.code AS point_code, '
               'rd.version_no, e.result AS exec_result '
               + base + ' ORDER BY CASE d.status WHEN "待修复" THEN 0 WHEN "修复中" THEN 1 ELSE 2 END, d.id DESC'
               ' LIMIT ? OFFSET ?', args + [per, (page - 1) * per])
    for d in rows:
        d['defect_no'] = _defect_no(d)
    counts = {}
    count_base = 'FROM %s WHERE 1=1' % D.t('qt_defects')
    count_args = []
    if cid:
        count_base += ' AND campaign_id=?'
        count_args.append(cid)
    if rid_filter:
        count_base += ' AND round_id=?'
        count_args.append(rid_filter)
    for s in D.DEFECT_STATUS:
        counts[s] = D.scalar('SELECT COUNT(*) ' + count_base + ' AND status=?', count_args + [s])
    counts['all'] = sum(counts.values())
    camps = D.q('SELECT id, name FROM %s ORDER BY id DESC' % D.t('qt_campaigns'))
    options = _bug_options(cid)
    edit_bug = None
    if edit_id.isdigit():
        edit_bug = D.one('SELECT d.*, c.name AS campaign_name, cs.title AS case_title, cs.code AS case_code, '
                         'r.title AS req_title, CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 THEN r.code ELSE r.demand_no END AS req_code, p.title AS point_title, p.code AS point_code, '
                         'rd.version_no FROM %s d LEFT JOIN %s c ON c.id=d.campaign_id '
                         'LEFT JOIN %s cs ON cs.id=d.case_id LEFT JOIN %s r ON r.id=d.requirement_id '
                         'LEFT JOIN %s p ON p.id=d.point_id LEFT JOIN %s rd ON rd.id=d.round_id WHERE d.id=?'
                         % (D.t('qt_defects'), D.t('qt_campaigns'), D.t('qt_cases'), D.t('qt_requirements'),
                            D.t('qt_points'), D.t('qt_rounds')), (int(edit_id),))
        if edit_bug:
            edit_bug['defect_no'] = _defect_no(edit_bug)
            if edit_bug.get('campaign_id') and str(edit_bug['campaign_id']) != str(cid):
                options = _bug_options(edit_bug['campaign_id'])
    return render_template('qt_bugs.html', **_ctx(page='bugs', rows=rows, counts=counts, cid=cid,
                                                  rid_filter=rid_filter, status=status, q=q, camps=camps,
                                                  rounds=options['rounds'], reqs=options['reqs'],
                                                  points=options['points'], cases=options['cases'],
                                                  edit_bug=edit_bug,
                                                  cur=page, pages=pages, total=total))


@blueprint.route('/bugs/bulk', methods=['POST'])
def bug_bulk():
    """缺陷批量改状态 / 批量编辑 / 批量删除（旧版跨字段批量操作）。"""
    # v17.9.42.0：旧版批量改状态会绕过「按关系判权 + 状态机」，已下线。
    flash('缺陷批量改状态已下线：请在缺陷列表用状态下拉逐条推进，或在详情页转派。', 'warning')
    return redirect(url_for('dept_testing.defects'))
    if D.role() not in ('admin', 'user'):
        return _deny('访客只能查看缺陷')
    ids = [int(x) for x in request.form.getlist('ids') if x.isdigit()]
    action = (request.form.get('action') or '').strip()
    if not ids:
        flash('请先勾选缺陷', 'error')
        return redirect(request.referrer or url_for('dept_testing.bugs'))
    rows = D.q('SELECT * FROM %s WHERE id IN (%s)' % (D.t('qt_defects'), ','.join('?' * len(ids))), tuple(ids))
    done = skipped = 0
    failed = []
    status = (request.form.get('status') or '').strip()
    if action in ('status', 'edit') and status and status not in D.DEFECT_STATUS:
        flash('缺陷状态不合法', 'error')
        return redirect(request.referrer or url_for('dept_testing.bugs'))
    links_present = any(k in request.form for k in ('requirement_id', 'point_id', 'case_id'))

    def _val(key, old):
        if key not in request.form:
            return old or 0
        raw = (request.form.get(key) or '').strip()
        if raw in ('', '-1'):
            return old or 0
        if raw == '0':
            return 0
        return int(raw) if raw.isdigit() else old or 0

    for b in rows:
        camp = _campaign_or_404(b.get('campaign_id') or 0) if b.get('campaign_id') else None
        ok = bool(camp and D.can_edit(camp))
        if not ok and b.get('round_id'):
            rr = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_rounds'), (b['round_id'],))
            ok = bool(rr and D.can_edit_round(rr))
        if not ok:
            skipped += 1
            continue
        if action == 'delete' and not D.is_admin():
            skipped += 1
            continue
        if action == 'status':
            D.run('UPDATE %s SET status=?, updated_at=? WHERE id=?' % D.t('qt_defects'), (status, D.now(), b['id']))
            done += 1
        elif action == 'edit':
            desc = (request.form.get('description') or '').strip() or b['description']
            zentao = (request.form.get('zentao_url') or '').strip() or (b.get('zentao_url') or '')
            new_status = status or b['status']
            cid = b.get('campaign_id') or 0
            rid = b.get('round_id') or 0
            req_id = _val('requirement_id', b.get('requirement_id'))
            point_id = _val('point_id', b.get('point_id'))
            case_id = _val('case_id', b.get('case_id'))
            err = _apply_bug_update(b, new_status, desc, zentao, cid, rid, req_id, point_id, case_id, links_present)
            if err:
                skipped += 1
                failed.append('%s：%s' % (_defect_no(b), err))
            else:
                done += 1
        elif action == 'delete':
            if b.get('exec_id'):
                _detach_bug_exec(b)
            D.run('DELETE FROM %s WHERE id=?' % D.t('qt_defects'), (b['id'],))
            done += 1
        else:
            flash('批量动作不合法', 'error')
            return redirect(request.referrer or url_for('dept_testing.bugs'))
    for rid in {b.get('round_id') for b in rows if b.get('round_id') and action == 'status'}:
        D.sync_round(rid)
    msg = '批量处理完成：成功 %d 条%s' % (done, ('，跳过 %d 条（无权或状态不变）' % skipped) if skipped else '')
    if failed:
        msg += '；未通过：' + '；'.join(failed[:3]) + (' 等' if len(failed) > 3 else '')
    flash(msg, 'success' if done else 'warning')
    return redirect(request.referrer or url_for('dept_testing.bugs'))


@blueprint.route('/bugs/export')
def bug_export():
    cid = request.args.get('campaign') or ''
    status = request.args.get('status') or ''
    rid = request.args.get('round') or ''
    product = (request.args.get('product') or '').strip()
    q = (request.args.get('q') or '').strip()
    # v17.11.4.5：导出和列表用同一套任务归属（缺陷自带任务，没有就看所在轮次的任务），
    # 否则按独立测试任务筛完再导出，文件里的记录对不上。
    _eff = 'COALESCE(NULLIF(COALESCE(d.campaign_id,0),0), COALESCE(rd.campaign_id,0), 0)'
    _prod = ('COALESCE(NULLIF(d.product_code,""), NULLIF(c.product_code,""), '
             'NULLIF(rc.product_code,""), NULLIF(cs.product_code,""), "")')
    sql = ('SELECT d.*, ' + _prod + ' AS prod_code, '
           'COALESCE(c.name, rc.name) AS campaign_name, cs.code AS case_code, cs.title AS case_title, '
           'rd.version_no, CASE WHEN qr.demand_no IS NULL OR length(qr.demand_no)=0 THEN qr.code ELSE qr.demand_no END AS req_code, qr.title AS req_title FROM %s d '
           'LEFT JOIN %s c ON c.id=d.campaign_id LEFT JOIN %s cs ON cs.id=d.case_id '
           'LEFT JOIN %s rd ON rd.id=d.round_id '
           'LEFT JOIN %s rc ON rc.id=rd.campaign_id '
           'LEFT JOIN %s qr ON qr.id=d.requirement_id WHERE 1=1'
           % (D.t('qt_defects'), D.t('qt_campaigns'), D.t('qt_cases'), D.t('qt_rounds'),
              D.t('qt_campaigns'), D.t('qt_requirements')))
    args = []
    if cid:
        # v17.11.4.6：与列表同一套筛选——任务归属 + 复验带入映射；「独立缺陷」不含被复验带走的。
        try:
            _cid = int(cid)
        except (TypeError, ValueError):
            _cid = 0
        if _cid:
            _matched = ('(%s=? OR d.id IN (SELECT defect_id FROM %s WHERE campaign_id=?))'
                        % (_eff, D.t('qt_task_defect_links')))
            args += [_cid, _cid]
        else:
            _matched = ('(%s=0 AND d.id NOT IN (SELECT defect_id FROM %s))'
                        % (_eff, D.t('qt_task_defect_links')))
        sql += ' AND ' + _matched
    if product:
        if product == '__blank__':
            sql += ' AND ' + _prod + '=""'
        else:
            sql += ' AND ' + _prod + '=?'
            args.append(product)
    if status:
        sql += ' AND d.status=?'
        args.append(status)
    if rid:
        sql += ' AND d.round_id=?'
        args.append(rid)
    if q:
        _qc, _qa = listkit.like_any(q, ['d.description', 'd.bug_no', 'qr.code',
                                        'qr.demand_no', 'cs.code'])
        sql += (' AND ' + _qc)
        args += _qa
    rows = D.q(sql + ' ORDER BY d.id DESC', args)
    data = _excel().build_sheet(
        ['平台编号', '缺陷编号', '缺陷描述', '产品', '严重程度', '优先级', '缺陷类型', '状态', '处理人',
         '任务', '版本', '轮次', '关联需求', '关联用例', '复现步骤',
         '预期结果', '实际结果', '解决说明', '禅道链接', '环境', '重开次数', '登记人', '登记时间', '更新时间'],
        [[_defect_no(d), d.get('bug_no') or '', d['description'] or '', d.get('prod_code') or '未关联',
          d.get('severity') or '',
          d.get('priority') or '', d.get('defect_type') or '', d.get('status') or '',
          _display_user(d.get('assignee') or ''),
          d['campaign_name'] or '', d.get('found_version') or d.get('version_no') or '',
          d.get('round_name') or '',
          ((d['req_code'] + ' ' if d['req_code'] else '') + (d['req_title'] or '')).strip(),
          ((d['case_code'] + ' ' if d['case_code'] else '') + (d['case_title'] or '')).strip(),
          d.get('reproduce_steps') or '', d.get('expected_result') or '', d.get('actual_result') or '',
          d.get('resolution') or '', d['zentao_url'] or '', d.get('environment') or '',
          d.get('reopen_count') or 0, _display_user(d['created_by']), d['created_at'], d['updated_at']]
         for d in rows], '缺陷')
    return send_file(io.BytesIO(data), as_attachment=True, download_name='缺陷导出.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@blueprint.route('/bugs/new', methods=['POST'])
def bug_new():
    # v17.9.42.0：旧版缺陷登记页已下线（/bugs 302 到 /defects），保留入口只为兼容旧书签；
    # 不再写库，避免绕过新版「按关系判权 + 5 态状态机」直接造缺陷。
    flash('缺陷登记已统一到缺陷管理页，请从「缺陷管理 → 登记缺陷」进入。', 'warning')
    return redirect(url_for('dept_testing.defects'))
    if D.role() not in ('admin', 'user'):
        return _deny('访客不能登记缺陷')
    f = request.form
    desc = (f.get('description') or '').strip()
    bug_no = (f.get('bug_no') or '').strip()
    if not desc:
        flash('缺陷描述必填', 'error')
        return redirect(url_for('dept_testing.bugs'))
    status = (f.get('status') or '待修复').strip()
    if status not in D.DEFECT_STATUS:
        flash('缺陷状态不合法', 'error')
        return redirect(url_for('dept_testing.bugs'))
    cid, rid, req_id, point_id, case_id, err = _validate_bug_links(
        _as_int(f.get('campaign_id') or 0), _as_int(f.get('round_id') or 0), _as_int(f.get('requirement_id') or 0),
        _as_int(f.get('test_point_id') or 0), _as_int(f.get('case_id') or 0))
    if err:
        flash(err, 'error')
        return redirect(url_for('dept_testing.bugs', campaign=cid or ''))
    if cid:
        c = _campaign_or_404(cid)
        if not c or not D.can_edit(c):
            return _deny('只能给自己有编辑权限的任务登记缺陷')
    conflict = _bug_exec_conflict(rid, case_id)
    if conflict:
        flash('该用例在此迭代已有缺陷记录（BUG-%04d），请直接编辑那一条' % conflict['id'], 'error')
        return redirect(url_for('dept_testing.bugs', campaign=cid or ''))
    zentao = _safe_url(f.get('zentao_url'))
    bid = D.run('INSERT INTO %s(campaign_id, round_id, requirement_id, point_id, case_id, bug_no, description, zentao_url, status, '
                'exec_id, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?)' % D.t('qt_defects'),
                (cid, rid, req_id, point_id, case_id, bug_no, desc, zentao, status, D.my_name(), D.now(), D.now()))
    if not bug_no:
        bug_no = _defect_no(bid)
        D.run('UPDATE %s SET bug_no=? WHERE id=?' % D.t('qt_defects'), (bug_no, bid))
    exec_id = _ensure_bug_exec(rid, case_id, desc, zentao, status, bug_no) if rid and case_id else 0
    if exec_id:
        D.run('UPDATE %s SET exec_id=? WHERE id=?' % D.t('qt_defects'), (exec_id, bid))
    if rid:
        D.sync_round(rid)
    flash('缺陷已登记%s' % ('，并已联动用例执行记录' if exec_id else ''), 'success')
    return redirect(url_for('dept_testing.bugs', campaign=cid or ''))


@blueprint.route('/bugs/<int:bid>/update', methods=['POST'])
def bug_update(bid):
    # v17.9.42.0：旧版行内/弹窗改缺陷已下线，统一在缺陷详情页操作。
    flash('缺陷的改状态、转派、备注已统一到缺陷详情页，请从列表打开。', 'warning')
    return redirect(url_for('dept_testing.defect_page', bid=bid))
    b = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
    if not b:
        return redirect(url_for('dept_testing.bugs'))
    if D.role() not in ('admin', 'user'):
        return _deny('访客只能查看缺陷')
    camp = _campaign_or_404(b.get('campaign_id') or 0) if b.get('campaign_id') else None
    ok = bool(camp and D.can_edit(camp))
    if not ok and b.get('round_id'):
        rr = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_rounds'), (b['round_id'],))
        ok = bool(rr and D.can_edit_round(rr))
    if not ok:
        return _deny('只能修改自己有编辑权限的任务/迭代下的缺陷')
    f = request.form
    status = (f.get('status') or b['status']).strip()
    if status not in D.DEFECT_STATUS:
        flash('缺陷状态不合法', 'error')
        return redirect(url_for('dept_testing.bugs'))
    links_changed = any(k in f for k in ('campaign_id', 'round_id', 'requirement_id', 'point_id', 'case_id'))
    cid = _as_int(f.get('campaign_id') or b.get('campaign_id') or 0) if 'campaign_id' in f else (b.get('campaign_id') or 0)
    rid = _as_int(f.get('round_id') or 0) if 'round_id' in f else (b.get('round_id') or 0)
    req_id = _as_int(f.get('requirement_id') or 0) if 'requirement_id' in f else (b.get('requirement_id') or 0)
    point_id = _as_int(f.get('test_point_id') or f.get('point_id') or 0) if ('test_point_id' in f or 'point_id' in f) else (b.get('point_id') or 0)
    case_id = _as_int(f.get('case_id') or 0) if 'case_id' in f else (b.get('case_id') or 0)
    desc = (f.get('description') or b['description']).strip()
    zentao = _safe_url(f.get('zentao_url')) if 'zentao_url' in f else (b.get('zentao_url') or '')
    err = _apply_bug_update(b, status, desc, zentao, cid, rid, req_id, point_id, case_id, links_changed)
    if err:
        flash(err, 'error')
        return redirect(url_for('dept_testing.bugs', campaign=b.get('campaign_id') or '', edit=bid))
    if 'bug_no' in f:
        D.run('UPDATE %s SET bug_no=?, updated_at=? WHERE id=?' % D.t('qt_defects'),
              ((f.get('bug_no') or '').strip(), D.now(), bid))
    flash('缺陷已更新', 'success')
    return redirect(url_for('dept_testing.bugs', campaign=b.get('campaign_id') or ''))


@blueprint.route('/bugs/<int:bid>/delete', methods=['POST'])
def bug_delete(bid):
    # v17.9.42.0：旧版删除入口下线，避免绕过新模型的关系权限；管理员在缺陷详情页处理。
    flash('缺陷删除已收口到缺陷详情页（管理员）。', 'warning')
    return redirect(url_for('dept_testing.defect_page', bid=bid))
    b = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
    if not b:
        return redirect(url_for('dept_testing.bugs'))
    if not D.is_admin():
        return _deny('只有测试管理员可以删除缺陷')
    if b.get('exec_id'):
        _detach_bug_exec(b, exclude_id=bid)
    D.run('DELETE FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
    flash('缺陷已删除，后续同步不会再自动重建', 'success')
    return redirect(url_for('dept_testing.bugs', campaign=b.get('campaign_id') or ''))


# ==================== 用例库 ====================
def _library_where(kind):
    cid = (request.args.get('campaign') or '').strip()
    args, where = [], ['x.deleted_at IS NULL']
    if cid == '0':
        where.append('x.campaign_id=0')
    elif cid:
        where.append('x.campaign_id=?')
        args.append(cid)
    q = (request.args.get('q') or '').strip()
    if q:
        _qc, _qa = listkit.like_any(q, ['x.title', 'x.code'])
        where.append(_qc)
        args += _qa
    for field in ('priority', 'source', 'system_type', 'module', 'developer', 'tester', 'req_type',
                  'case_type', 'test_env', 'review_status'):
        val = (request.args.get(field) or '').strip()
        if not val:
            continue
        if kind == 'requirements':
            if field in ('priority', 'source', 'system_type', 'module', 'developer', 'tester', 'req_type'):
                where.append('x.%s=?' % field)
                args.append(val)
        else:
            if kind == 'points':
                # 测试点自身没有优先级/类别等字段，统一按所属需求筛选。
                if field in ('priority', 'source', 'system_type', 'module', 'developer', 'tester', 'req_type'):
                    where.append('rq.%s=?' % field)
                    args.append(val)
            elif field in ('priority', 'case_type', 'test_env', 'review_status'):
                where.append('x.%s=?' % field)
                args.append(val)
            elif field in ('source', 'system_type', 'module', 'developer', 'tester', 'req_type'):
                where.append('rq.%s=?' % field)
                args.append(val)
    orphan = request.args.get('orphan') == '1'
    if orphan:
        if kind == 'requirements':
            where.append('NOT EXISTS (SELECT 1 FROM %s p WHERE p.requirement_id=x.id AND p.deleted_at IS NULL)' % D.t('qt_points'))
        elif kind == 'cases':
            where.append('(COALESCE(x.requirement_id,0)=0 OR rq.id IS NULL)')
        else:
            where.append('(COALESCE(x.requirement_id,0)=0 OR rq.id IS NULL)')
    return cid, where, args


@blueprint.route('/library')
def library():
    return redirect(url_for('dept_testing.assets'))
    kind = request.args.get('kind') or 'requirements'
    if kind not in ('requirements', 'points', 'cases'):
        kind = 'requirements'
    cid, where, args = _library_where(kind)
    try:
        page = max(_as_int(request.args.get('page') or 1), 1)
    except (TypeError, ValueError):
        page = 1
    per = 40
    camps = D.q('SELECT id, name, product_code, target_version FROM %s ORDER BY id DESC' % D.t('qt_campaigns'))
    if kind == 'requirements':
        base = ('FROM %s x LEFT JOIN %s c ON c.id=x.campaign_id WHERE %s'
                % (D.t('qt_requirements'), D.t('qt_campaigns'), ' AND '.join(where)))
        total = D.scalar('SELECT COUNT(*) ' + base, args)
        pages = max((total + per - 1) // per, 1)
        page = min(page, pages)
        rows = D.q('SELECT x.*, c.name AS campaign_name ' + base +
                   ' ORDER BY x.id DESC LIMIT %d OFFSET %d' % (per, (page - 1) * per), args)
        ids = [x['id'] for x in rows]
        point_counts, case_counts, approved_counts, reviewers = {}, {}, {}, {}
        if ids:
            marks = ','.join('?' * len(ids))
            for r in D.q('SELECT requirement_id, COUNT(*) AS c FROM %s '
                         'WHERE deleted_at IS NULL AND requirement_id IN (%s) GROUP BY requirement_id'
                         % (D.t('qt_points'), marks), tuple(ids)):
                point_counts[r['requirement_id']] = r['c']
            case_rows = D.q('SELECT id, requirement_id, review_status FROM %s '
                            'WHERE deleted_at IS NULL AND requirement_id IN (%s)'
                            % (D.t('qt_cases'), marks), tuple(ids))
            case_ids = [r['id'] for r in case_rows]
            for r in case_rows:
                case_counts[r['requirement_id']] = case_counts.get(r['requirement_id'], 0) + 1
                if r.get('review_status') == 'approved':
                    approved_counts[r['requirement_id']] = approved_counts.get(r['requirement_id'], 0) + 1
            if case_ids:
                cmarks = ','.join('?' * len(case_ids))
                for rv in D.q('SELECT case_id, reviewer FROM %s WHERE case_id IN (%s)'
                              % (D.t('qt_case_reviewers'), cmarks), tuple(case_ids)):
                    reviewers.setdefault(rv['case_id'], set()).add(rv['reviewer'])
        for x in rows:
            x['campaign_name'] = x.get('campaign_name') or '公共资产库'
            x['point_count'] = point_counts.get(x['id'], 0)
            x['case_count'] = case_counts.get(x['id'], 0)
            x['approved_count'] = approved_counts.get(x['id'], 0)
            cids = [r['id'] for r in case_rows if r['requirement_id'] == x['id']] if ids else []
            x['review_names'] = '、'.join(sorted({n for cid in cids for n in reviewers.get(cid, set())}))
    elif kind == 'points':
        base = ('FROM %s x LEFT JOIN %s c ON c.id=x.campaign_id LEFT JOIN %s rq ON rq.id=x.requirement_id WHERE %s'
                % (D.t('qt_points'), D.t('qt_campaigns'), D.t('qt_requirements'), ' AND '.join(where)))
        total = D.scalar('SELECT COUNT(*) ' + base, args)
        pages = max((total + per - 1) // per, 1)
        page = min(page, pages)
        rows = D.q('SELECT x.*, c.name AS campaign_name, CASE WHEN rq.demand_no IS NULL OR length(rq.demand_no)=0 THEN rq.code ELSE rq.demand_no END AS req_code, rq.title AS req_title, rq.module AS req_module, '
                   'rq.source AS req_source ' + base +
                   ' ORDER BY x.id DESC LIMIT %d OFFSET %d' % (per, (page - 1) * per), args)
        for x in rows:
            x['campaign_name'] = x.get('campaign_name') or '公共资产库'
    else:
        base = ('FROM %s x LEFT JOIN %s c ON c.id=x.campaign_id LEFT JOIN %s rq ON rq.id=x.requirement_id '
                'LEFT JOIN %s p ON p.id=x.point_id WHERE %s'
                % (D.t('qt_cases'), D.t('qt_campaigns'), D.t('qt_requirements'), D.t('qt_points'), ' AND '.join(where)))
        total = D.scalar('SELECT COUNT(*) ' + base, args)
        pages = max((total + per - 1) // per, 1)
        page = min(page, pages)
        rows = D.q('SELECT x.*, c.name AS campaign_name, CASE WHEN rq.demand_no IS NULL OR length(rq.demand_no)=0 THEN rq.code ELSE rq.demand_no END AS req_code, rq.title AS req_title, rq.module AS req_module, '
                   'rq.source AS req_source, p.title AS point_title ' + base +
                   ' ORDER BY x.id DESC LIMIT %d OFFSET %d' % (per, (page - 1) * per), args)
        ids = [x['id'] for x in rows]
        rv = {}
        if ids:
            for r in D.q('SELECT * FROM %s WHERE case_id IN (%s) ORDER BY id'
                         % (D.t('qt_case_reviewers'), ','.join('?' * len(ids))), tuple(ids)):
                rv.setdefault(r['case_id'], []).append(r)
        for x in rows:
            x['campaign_name'] = x.get('campaign_name') or '公共资产库'
            rs = rv.get(x['id'], [])
            x['reviewers_text'] = '、'.join('%s:%s' % (r['reviewer'], {'pending': '待评', 'approved': '通过', 'rejected': '打回'}.get(r['decision'], r['decision']))
                                          for r in rs)
            x['reviewed_at'] = max([r.get('reviewed_at') or '' for r in rs] or [''])
    # 筛选选项从全量资产取，避免翻页后选项消失
    def _opts(table, field):
        return [x[field] for x in D.q('SELECT DISTINCT %s FROM %s WHERE deleted_at IS NULL AND COALESCE(%s,"")!="" ORDER BY %s'
                                      % (field, D.t(table), field, field)) if x.get(field)]
    filter_options = {
        'priorities': _opts('qt_requirements', 'priority'),
        'sources': _opts('qt_requirements', 'source'),
        'system_types': _opts('qt_requirements', 'system_type'),
        'modules': _opts('qt_requirements', 'module'),
        'developers': _opts('qt_requirements', 'developer'),
        'testers': _opts('qt_requirements', 'tester'),
        'req_types': _opts('qt_requirements', 'req_type'),
        'case_types': _opts('qt_cases', 'case_type'),
        'test_envs': _opts('qt_cases', 'test_env'),
    }
    return render_template('qt_library.html', **_ctx(page='library', rows=rows, kind=kind, cid=cid,
                                                    q=request.args.get('q') or '', camps=camps,
                                                    cur=page, pages=pages, total=total,
                                                    filter_options=filter_options,
                                                    library_editable=D.can_edit_library(),
                                                    library_manage=D.can_edit_library(),
                                                    library_admin=D.is_admin(),
                                                    shared_reqs=D.q('SELECT id, code, title FROM %s WHERE campaign_id=0 AND deleted_at IS NULL ORDER BY id DESC' % D.t('qt_requirements')),
                                                    shared_points=D.q('SELECT p.id, p.code, p.title, CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 THEN r.code ELSE r.demand_no END AS req_code FROM %s p LEFT JOIN %s r ON r.id=p.requirement_id WHERE p.campaign_id=0 AND p.deleted_at IS NULL ORDER BY p.id DESC' % (D.t('qt_points'), D.t('qt_requirements'))),
                                                    users=_platform_users()))


@blueprint.route('/library/requirement/<int:rid>/children')
def library_requirement_children(rid):
    """按需加载需求下的测试点/用例，避免资产首页一次性渲染全部嵌套表。"""
    if not D.can_view():
        return jsonify({'ok': False, 'msg': '无权查看'}), 403
    req = D.one('SELECT id, code, title FROM %s WHERE id=? AND deleted_at IS NULL' % D.t('qt_requirements'), (rid,))
    if not req:
        return jsonify({'ok': False, 'msg': '需求不存在'}), 404
    points = D.q('SELECT id, code, title, design_method, expected FROM %s '
                 'WHERE requirement_id=? AND deleted_at IS NULL ORDER BY id' % D.t('qt_points'), (rid,))
    cases = D.q('SELECT cs.id, cs.code, cs.title, cs.priority, cs.case_type, cs.test_env, cs.review_status, '
                'p.title AS point_title FROM %s cs LEFT JOIN %s p ON p.id=cs.point_id '
                'WHERE cs.requirement_id=? AND cs.deleted_at IS NULL ORDER BY cs.id'
                % (D.t('qt_cases'), D.t('qt_points')), (rid,))
    return jsonify({'ok': True, 'points': points, 'cases': cases})


@blueprint.route('/library/trash')
def library_trash():
    cid = request.args.get('campaign') or ''
    args = [cid] if cid else []
    cond = ' AND x.campaign_id=?' if cid else ''
    sections = []
    for kind, table, label in (('requirement', 'qt_requirements', '需求'), ('point', 'qt_points', '测试点'),
                               ('case', 'qt_cases', '用例')):
        rows = D.q('SELECT x.*, c.name AS campaign_name FROM %s x LEFT JOIN %s c ON c.id=x.campaign_id '
                   'WHERE x.deleted_at IS NOT NULL %s ORDER BY x.deleted_at DESC LIMIT 300'
                   % (D.t(table), D.t('qt_campaigns'), cond), args)
        for x in rows:
            x['campaign_name'] = x.get('campaign_name') or '公共资产库'
        sections.append({'kind': kind, 'label': label, 'rows': rows})
    camps = D.q('SELECT id, name, product_code, target_version FROM %s ORDER BY id DESC' % D.t('qt_campaigns'))
    return render_template('qt_library_trash.html', **_ctx(page='library', sections=sections, cid=cid, camps=camps,
                                                          library_manage=D.can_edit_library(), library_admin=D.is_admin(),
                                                          library_editable=D.can_edit_library()))


@blueprint.route('/library/new/<kind>', methods=['POST'])
def library_new(kind):
    if not D.can_edit_library():
        return _deny('只有被授权的用例库维护人可以操作')
    f = request.form
    if kind == 'requirement':
        title = (f.get('title') or '').strip()
        if not title:
            flash('需求标题必填', 'error')
            return redirect(url_for('dept_testing.library', kind='requirements'))
        missing = _missing_req_field(f)
        if missing:
            flash('%s必填，请用下拉选项选择' % missing, 'error')
            return redirect(url_for('dept_testing.library', kind='requirements'))
        _upsert_requirement(0, {
            'code': D.next_code('requirement'), 'title': title, 'description': f.get('description'),
            'priority': f.get('priority') or '中', 'req_type': f.get('req_type'), 'source': f.get('source'),
            'system_type': f.get('system_type'), 'module': f.get('module'), 'developer': f.get('developer'),
            'tester': f.get('tester'), 'acceptance': f.get('acceptance')})
        flash('共享需求已新增；任务可在转测单里按模块引用', 'success')
        return redirect(url_for('dept_testing.library', kind='requirements', campaign='0'))
    if kind == 'point':
        title = (f.get('title') or '').strip()
        req_id = _as_int(f.get('requirement_id') or 0)
        if not title:
            flash('测试点描述必填', 'error')
            return redirect(url_for('dept_testing.library', kind='points'))
        if req_id and not D.one('SELECT 1 FROM %s WHERE id=? AND campaign_id=0 AND deleted_at IS NULL'
                                % D.t('qt_requirements'), (req_id,)):
            flash('共享测试点只能挂共享需求', 'error')
            return redirect(url_for('dept_testing.library', kind='points'))
        D.run('INSERT INTO %s(campaign_id, code, requirement_id, title, design_method, expected, created_at, updated_at) '
              'VALUES (0,?,?,?,?,?,?,?)' % D.t('qt_points'),
              (D.next_code('point'), req_id, title, (f.get('design_method') or '').strip(),
               (f.get('expected') or '').strip(), D.now(), D.now()))
        flash('共享测试点已新增', 'success')
        return redirect(url_for('dept_testing.library', kind='points', campaign='0'))
    if kind == 'case':
        title = (f.get('title') or '').strip()
        req_id = _as_int(f.get('requirement_id') or 0)
        point_id = _as_int(f.get('point_id') or 0)
        if not title:
            flash('用例标题必填', 'error')
            return redirect(url_for('dept_testing.library', kind='cases'))
        if req_id and not D.one('SELECT 1 FROM %s WHERE id=? AND campaign_id=0 AND deleted_at IS NULL'
                                % D.t('qt_requirements'), (req_id,)):
            flash('共享用例只能挂共享需求', 'error')
            return redirect(url_for('dept_testing.library', kind='cases'))
        if point_id and not D.one('SELECT 1 FROM %s WHERE id=? AND campaign_id=0 AND deleted_at IS NULL'
                                  % D.t('qt_points'), (point_id,)):
            flash('共享用例只能挂共享测试点', 'error')
            return redirect(url_for('dept_testing.library', kind='cases'))
        point = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_points'), (point_id,)) if point_id else None
        if point and req_id and point.get('requirement_id') and int(point['requirement_id']) != req_id:
            flash('测试点不属于所选需求，请让两者保持一致', 'error')
            return redirect(url_for('dept_testing.library', kind='cases'))
        if point and not req_id:
            req_id = int(point.get('requirement_id') or 0)
        new_id = D.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, case_type, '
              'test_env, precondition, steps, expected, review_status, created_at, updated_at) '
              'VALUES (0,?,?,?,?,?,?,?,?,?,?,?,"draft",?,?)' % D.t('qt_cases'),
              (D.next_code('case'), (f.get('ref_code') or '').strip(), title,
               req_id, point_id, (f.get('priority') or '中').strip(), (f.get('case_type') or '').strip(),
               (f.get('test_env') or '').strip(), (f.get('precondition') or '').strip(),
               (f.get('steps') or '').strip(), (f.get('expected') or '').strip(), D.now(), D.now()))
        D.audit_library('case', new_id, 'create', before=None,
                        after=D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_cases'), (new_id,)),
                        reason='公共用例库新增')
        flash('共享用例已新增', 'success')
        return redirect(url_for('dept_testing.library', kind='cases', campaign='0'))
    flash('资产类型不合法', 'error')
    return redirect(url_for('dept_testing.library'))


@blueprint.route('/library/import/<kind>', methods=['POST'])
def library_import(kind):
    if not D.can_edit_library():
        return _deny('只有被授权的用例库维护人可以操作')
    fs = request.files.get('file')
    if not fs or not fs.filename:
        flash('请选择 Excel 文件', 'error')
        return redirect(url_for('dept_testing.library', kind='requirements'))
    data = fs.read()
    if len(data) > 30 * 1024 * 1024:
        flash('导入文件不能超过 30MB', 'error')
        return redirect(url_for('dept_testing.library'))
    try:
        if kind == 'requirements':
            stats = _import_requirements(0, data)
        elif kind == 'test-points':
            stats = _import_points(0, data)
        elif kind == 'req-points':
            stats = _import_req_points(0, data)
        elif kind == 'test-cases':
            stats = _import_cases(0, data)
        else:
            flash('导入类型不合法', 'error')
            return redirect(url_for('dept_testing.library'))
    except Exception as e:
        flash('解析失败：%s（请确认文件为 .xlsx 且首行是表头）' % e, 'error')
        return redirect(url_for('dept_testing.library'))
    _import_log(0, kind, stats)
    flash('共享库导入完成：新增 %(created)d 条、更新 %(updated)d 条、跳过 %(skipped)d 条' % stats, 'success')
    tab = {'requirements': 'requirements', 'test-points': 'points', 'req-points': 'points', 'test-cases': 'cases'}[kind]
    return redirect(url_for('dept_testing.library', kind=tab, campaign='0'))


@blueprint.route('/library/bulk/<kind>', methods=['POST'])
def library_bulk(kind):
    if not D.can_edit_library():
        return _deny('只有被授权的用例库维护人可以操作')
    table = {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}.get(kind)
    if not table:
        flash('批量对象类型不合法', 'error')
        return redirect(url_for('dept_testing.library'))
    ids = [int(x) for x in request.form.getlist('ids') if x.isdigit()]
    if not ids:
        flash('请先勾选要处理的行', 'error')
        return redirect(request.referrer or url_for('dept_testing.library'))
    rows = D.q('SELECT * FROM %s WHERE deleted_at IS NULL AND id IN (%s)'
               % (D.t(table), ','.join('?' * len(ids))), tuple(ids))
    action = (request.form.get('action') or '').strip()
    if action == 'update':
        fields = [f for f in BULK_FIELDS[kind] if (request.form.get(f) or '').strip()]
        if not fields:
            flash('批量修改至少要填写一个字段', 'error')
        else:
            sets = ', '.join('%s=?' % f for f in fields) + ', updated_at=?'
            for row in rows:
                D.run('UPDATE %s SET %s WHERE id=?' % (D.t(table), sets),
                      tuple((request.form.get(f) or '').strip() for f in fields) + (D.now(), row['id']))
                D.audit_library(kind, row['id'], 'bulk_update', before=row,
                                after=D.one('SELECT * FROM %s WHERE id=?' % D.t(table), (row['id'],)),
                                reason='测试资产批量修改')
            flash('已批量更新 %d 条' % len(rows), 'success')
    elif action == 'delete':
        if not D.is_admin():
            return _deny('只有被授权的用例库维护人可以删除资产')
        for row in rows:
            _soft_delete(row['campaign_id'], kind, row['id'])
        flash('已把 %d 条移入回收站' % len(rows), 'success')
    elif action == 'copy':
        if not D.is_admin():
            return _deny('只有被授权的用例库维护人可以批量复制资产')
        n = 0
        for row in rows:
            cid = row.get('campaign_id') or 0
            if kind == 'requirement':
                n += _copy_requirement(cid, row)
            elif kind == 'point':
                D.run('INSERT INTO %s(campaign_id, code, requirement_id, title, design_method, expected, created_at, updated_at) '
                      'VALUES (?,?,?,?,?,?,?,?)' % D.t('qt_points'),
                      (cid, _new_code('point'), row.get('requirement_id') or 0, '%s（副本）' % row['title'],
                       row.get('design_method') or '', row.get('expected') or '', D.now(), D.now()))
                n += 1
            else:
                new_id = D.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, case_type, '
                      'test_env, precondition, steps, expected, review_status, created_at, updated_at) '
                      'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,"draft",?,?)' % D.t('qt_cases'),
                      (cid, _new_code('case'), row.get('ref_code') or '', '%s（副本）' % row['title'],
                       row.get('requirement_id') or 0, row.get('point_id') or 0, row.get('priority') or '中',
                       row.get('case_type') or '', row.get('test_env') or '', row.get('precondition') or '',
                       row.get('steps') or '', row.get('expected') or '', D.now(), D.now()))
                D.audit_library('case', new_id, 'copy', before=row,
                                after=D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_cases'), (new_id,)),
                                reason='用例库批量复制')
                n += 1
        flash('已复制 %d 条，副本编号自动重排' % n, 'success')
    elif action == 'submit_review' and kind == 'case':
        reviewers = [x.strip() for x in request.form.getlist('reviewers') if x.strip()]
        reviewers = [x for x in dict.fromkeys(reviewers) if x in {u['username'] for u in _platform_users()}]
        if not reviewers:
            flash('请选择至少一名有效评审人', 'error')
        else:
            n = 0
            for row in rows:
                if (row.get('review_status') or 'draft') not in ('draft', 'rejected'):
                    continue
                D.run('DELETE FROM %s WHERE case_id=?' % D.t('qt_case_reviewers'), (row['id'],))
                for rv in reviewers:
                    D.run('INSERT INTO %s(case_id, reviewer, decision, remark, created_at) VALUES (?,?,?,?,?)'
                          % D.t('qt_case_reviewers'), (row['id'], rv, 'pending', '', D.now()))
                D.run('UPDATE %s SET review_status="reviewing", final_reviewed_at=NULL, updated_at=? WHERE id=?'
                      % D.t('qt_cases'), (D.now(), row['id']))
                n += 1
            flash('已提交 %d 条用例会签评审' % n, 'success')
    else:
        flash('批量动作不合法', 'error')
    return redirect(request.referrer or url_for('dept_testing.library'))


@blueprint.route('/library/<kind>/<int:item_id>/delete', methods=['POST'])
def library_item_delete(kind, item_id):
    if not D.is_admin():
        return _deny('只有被授权的用例库维护人可以删除资产')
    table = {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}.get(kind)
    if not table:
        return redirect(url_for('dept_testing.library'))
    row = D.one('SELECT * FROM %s WHERE id=?' % D.t(table), (item_id,))
    if not row:
        flash('资产不存在', 'error')
        return redirect(url_for('dept_testing.library'))
    _soft_delete(row.get('campaign_id') or 0, kind, item_id)
    flash('已移入回收站', 'success')
    return redirect(request.referrer or url_for('dept_testing.library'))


@blueprint.route('/library/<kind>/<int:item_id>/update', methods=['POST'])
def library_item_update(kind, item_id):
    if not D.can_edit_library():
        return _deny('只有被授权的用例库维护人可以操作')
    table = {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}.get(kind)
    if not table:
        flash('资产类型不合法', 'error')
        return redirect(url_for('dept_testing.library'))
    row = D.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % D.t(table), (item_id,))
    if not row:
        flash('资产不存在或已删除', 'error')
        return redirect(url_for('dept_testing.library'))
    cid = int(row.get('campaign_id') or 0)
    allowed = {
        'requirement': ['title', 'description', 'priority', 'req_type', 'source', 'system_type', 'module',
                        'developer', 'tester', 'acceptance'],
        'point': ['title', 'requirement_id', 'design_method', 'expected'],
        'case': ['title', 'requirement_id', 'point_id', 'ref_code', 'priority', 'case_type', 'test_env',
                 'precondition', 'steps', 'expected'],
    }[kind]
    f = request.form
    payload = {x: (f.get(x) or '').strip() for x in allowed if x in f}
    if not payload:
        flash('没有可保存的字段', 'error')
        return redirect(request.referrer or url_for('dept_testing.library'))
    if not payload.get('title', row.get('title') or '').strip():
        flash('标题不能为空', 'error')
        return redirect(request.referrer or url_for('dept_testing.library'))
    if kind in ('point', 'case') and 'requirement_id' in payload:
        req_id = int(payload['requirement_id'] or 0)
        payload['requirement_id'] = req_id
        if req_id:
            req = D.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % D.t('qt_requirements'), (req_id,))
            if not req or int(req.get('campaign_id') or 0) != cid:
                flash('关联需求必须与当前资产同属一个范围（公共库或同一任务）', 'error')
                return redirect(request.referrer or url_for('dept_testing.library'))
    if kind == 'case':
        if 'point_id' in payload:
            point_id = int(payload['point_id'] or 0)
            payload['point_id'] = point_id
            if point_id:
                point = D.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % D.t('qt_points'), (point_id,))
                if not point or int(point.get('campaign_id') or 0) != cid:
                    flash('关联测试点必须与当前用例同属一个范围', 'error')
                    return redirect(request.referrer or url_for('dept_testing.library'))
                req_id = int(payload.get('requirement_id') or 0)
                if req_id and point.get('requirement_id') and int(point['requirement_id']) != req_id:
                    flash('测试点不属于所选需求，请让两者保持一致', 'error')
                    return redirect(request.referrer or url_for('dept_testing.library'))
                if not req_id and point.get('requirement_id'):
                    payload['requirement_id'] = int(point['requirement_id'])
    sets = ', '.join('%s=?' % x for x in payload) + ', updated_at=?'
    D.run('UPDATE %s SET %s WHERE id=? AND deleted_at IS NULL' % (D.t(table), sets),
          tuple(payload[x] for x in payload) + (D.now(), item_id))
    D.audit_library(kind, item_id, 'update', before=row,
                    after=D.one('SELECT * FROM %s WHERE id=?' % D.t(table), (item_id,)),
                    reason='测试资产编辑')
    if cid:
        _sync_campaign(cid)
    flash('已保存', 'success')
    nxt = (request.form.get('next') or '').strip()
    if nxt.startswith('/') and not nxt.startswith('//'):
        return redirect(nxt)
    return redirect(request.referrer or url_for('dept_testing.library'))


@blueprint.route('/library/<kind>/<int:item_id>/edit', methods=['GET', 'POST'])
def library_item_edit(kind, item_id):
    if not D.can_edit_library():
        return _deny('只有被授权的用例库维护人可以操作')
    table = {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}.get(kind)
    if not table:
        flash('资产类型不合法', 'error')
        return redirect(url_for('dept_testing.library'))
    row = D.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % D.t(table), (item_id,))
    if not row:
        flash('资产不存在或已删除', 'error')
        return redirect(url_for('dept_testing.library'))
    cid = int(row.get('campaign_id') or 0)
    reqs = D.q('SELECT * FROM %s WHERE deleted_at IS NULL AND campaign_id=? ORDER BY code, id'
               % D.t('qt_requirements'), (cid,))
    points = D.q('SELECT * FROM %s WHERE deleted_at IS NULL AND campaign_id=? ORDER BY requirement_id, id'
                 % D.t('qt_points'), (cid,))
    campaign = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_campaigns'), (cid,)) if cid else None
    return render_template('qt_library_edit.html', **_ctx(page='library', kind=kind, item=row, shared=not cid,
                                                          campaign=campaign, reqs=reqs, points=points))


@blueprint.route('/library/<kind>/<int:item_id>/restore', methods=['POST'])
def library_item_restore(kind, item_id):
    if not D.can_edit_library():
        return _deny('只有被授权的用例库维护人可以操作')
    table = {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}.get(kind)
    if not table:
        return redirect(url_for('dept_testing.library'))
    before = D.one('SELECT * FROM %s WHERE id=?' % D.t(table), (item_id,))
    D.run('UPDATE %s SET deleted_at=NULL, deleted_by="" WHERE id=?' % D.t(table), (item_id,))
    if before:
        D.audit_library(kind, item_id, 'restore', before=before,
                        after=D.one('SELECT * FROM %s WHERE id=?' % D.t(table), (item_id,)),
                        reason='测试资产恢复')
    flash('已恢复', 'success')
    return redirect(request.referrer or url_for('dept_testing.library_trash'))


@blueprint.route('/library/<kind>/<int:item_id>/purge', methods=['POST'])
def library_item_purge(kind, item_id):
    if not D.is_admin():
        return _deny('只有测试管理员可以彻底删除资产')
    table = {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}.get(kind)
    if not table:
        return redirect(url_for('dept_testing.library'))
    row = D.one('SELECT * FROM %s WHERE id=?' % D.t(table), (item_id,))
    if not row:
        flash('资产不存在', 'error')
        return redirect(url_for('dept_testing.library_trash'))
    _purge_item(row.get('campaign_id') or 0, kind, item_id)
    flash('已彻底删除，不可恢复', 'success')
    return redirect(url_for('dept_testing.library_trash'))


@blueprint.route('/library/export.csv')
def library_export():
    kind = request.args.get('kind') or 'requirements'
    if kind not in ('requirements', 'points', 'cases'):
        kind = 'requirements'
    _cid, clauses, args = _library_where(kind)
    where = ' AND '.join(clauses)
    if kind == 'cases':
        rows = D.q('SELECT x.*, c.name AS campaign_name, CASE WHEN rq.demand_no IS NULL OR length(rq.demand_no)=0 THEN rq.code ELSE rq.demand_no END AS req_code, p.title AS point_title '
                   'FROM %s x LEFT JOIN %s c ON c.id=x.campaign_id LEFT JOIN %s rq ON rq.id=x.requirement_id '
                   'LEFT JOIN %s p ON p.id=x.point_id WHERE %s ORDER BY x.id'
                   % (D.t('qt_cases'), D.t('qt_campaigns'), D.t('qt_requirements'), D.t('qt_points'), where), args)
        header = ['编号', '用例标题', '任务', '需求', '测试点', '优先级', '类型', '环境', '评审状态', '步骤', '预期']
        data = [[x['code'], x['title'], x.get('campaign_name') or '公共资产库', x.get('req_code') or '',
                 x.get('point_title') or '', x.get('priority') or '', x.get('case_type') or '',
                 x.get('test_env') or '', x.get('review_status') or '', x.get('steps') or '',
                 x.get('expected') or ''] for x in rows]
        name = '测试资产_用例.csv'
    elif kind == 'points':
        rows = D.q('SELECT x.*, c.name AS campaign_name, CASE WHEN rq.demand_no IS NULL OR length(rq.demand_no)=0 THEN rq.code ELSE rq.demand_no END AS req_code, rq.title AS req_title '
                   'FROM %s x LEFT JOIN %s c ON c.id=x.campaign_id LEFT JOIN %s rq ON rq.id=x.requirement_id '
                   'WHERE %s ORDER BY x.id'
                   % (D.t('qt_points'), D.t('qt_campaigns'), D.t('qt_requirements'), where), args)
        header = ['编号', '测试点', '任务', '需求', '设计方法', '预期']
        data = [[x['code'], x['title'], x.get('campaign_name') or '公共资产库',
                 (x.get('req_code') or '') + ' ' + (x.get('req_title') or ''),
                 x.get('design_method') or '', x.get('expected') or ''] for x in rows]
        name = '测试资产_测试点.csv'
    else:
        rows = D.q('SELECT x.*, c.name AS campaign_name, '
                   '(SELECT COUNT(*) FROM %s p WHERE p.requirement_id=x.id AND p.deleted_at IS NULL) points, '
                   '(SELECT COUNT(*) FROM %s cs WHERE cs.requirement_id=x.id AND cs.deleted_at IS NULL) cases '
                   'FROM %s x LEFT JOIN %s c ON c.id=x.campaign_id WHERE %s ORDER BY x.id'
                   % (D.t('qt_points'), D.t('qt_cases'), D.t('qt_requirements'), D.t('qt_campaigns'), where), args)
        header = ['编号', '需求标题', '任务', '优先级', '类别', '模块', '测试点', '用例', '验收标准', '描述']
        data = [[x['code'], x['title'], x.get('campaign_name') or '公共资产库', x.get('priority') or '',
                 x.get('source') or '', x.get('module') or '', x.get('points') or 0, x.get('cases') or 0,
                 x.get('acceptance') or '', x.get('description') or ''] for x in rows]
        name = '测试资产_需求.csv'
    buf = io.StringIO()
    buf.write('\ufeff')
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(data)
    return send_file(io.BytesIO(buf.getvalue().encode('utf-8')), as_attachment=True, download_name=name,
                     mimetype='text/csv; charset=utf-8')


@blueprint.route('/library/trace')
def library_trace():
    only_gap = request.args.get('gap', '1') != '0'
    try:
        page = max(_as_int(request.args.get('page') or 1), 1)
    except (TypeError, ValueError):
        page = 1
    per_page = 6
    rows_limit = 20
    total_campaigns = D.scalar('SELECT COUNT(*) FROM %s' % D.t('qt_campaigns')) or 0
    pages = max((total_campaigns + per_page - 1) // per_page, 1)
    page = min(page, pages)
    campaigns = D.q('SELECT * FROM %s ORDER BY id DESC LIMIT ? OFFSET ?' % D.t('qt_campaigns'),
                    (per_page, (page - 1) * per_page))
    items = []
    for c in campaigns:
        rows, summary = _trace_data(c['id'], 0, only_gap)
        items.append({'c': c, 'rows': rows[:rows_limit], 'summary': summary,
                      'more': max(len(rows) - rows_limit, 0), 'total_rows': len(rows)})
    return render_template('qt_library_trace.html', **_ctx(page='library', items=items, gap=only_gap,
                                                           trace_page=page, pages=pages,
                                                           total_campaigns=total_campaigns,
                                                           per_page=per_page, rows_limit=rows_limit))


# ==================== 分析 ====================
@blueprint.route('/analytics')
def analytics():
    def _int_arg(name):
        try:
            return max(_as_int(request.args.get(name) or 0), 0)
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
    defect_donut = charts.donut([('待修复', dagg.get('待修复', 0), '#dc2626'),
                                 ('修复中', dagg.get('修复中', 0), '#7c3aed'),
                                 ('待验证', dagg.get('已解决', 0), '#d97706'),
                                 ('已关闭', dagg.get('已关闭', 0), '#0f9d58')],
                                center_label=str(sum(dagg.values())), center_sub='缺陷')
    # v17.11.8.1：缺陷按产品分布（自身 → 任务 → 用例），跨产品的独立缺陷也能看出归属
    _pw, _pa = 'WHERE 1=1', []
    if rid:
        _pw += ' AND d.round_id=?'
        _pa.append(rid)
    elif cid:
        _pw += ' AND d.campaign_id=?'
        _pa.append(cid)
    by_prod = D.q('SELECT COALESCE(NULLIF(d.product_code,""), NULLIF(c.product_code,""), '
                  'NULLIF(cs.product_code,""), "未关联") label, COUNT(*) total '
                  'FROM %s d LEFT JOIN %s c ON c.id=d.campaign_id LEFT JOIN %s cs ON cs.id=d.case_id %s '
                  'GROUP BY label ORDER BY total DESC LIMIT 12'
                  % (D.t('qt_defects'), D.t('qt_campaigns'), D.t('qt_cases'), _pw), _pa)
    defect_prod_bars = charts.bars([(x['label'], x['total'], '') for x in by_prod], color_fn=lambda v, i: '#2563eb')
    round_rows = []
    for r in D.q('SELECT * FROM %s WHERE 1=1 %s ORDER BY id DESC LIMIT 20'
                 % (D.t('qt_rounds'), 'AND campaign_id=?' if cid and not rid else ''),
                 (cid,) if cid and not rid else ()):
        st = D.round_stats(r['id'])
        st['row'] = r
        round_rows.append(st)
    rate = round(agg.get('pass', 0) * 100.0 / total, 1) if total else 0

    # 四类维度报表：需求类型 / 需求模块 / 用例类型 / 测试环境（测试方法已从界面移除）
    case_cid = cid
    if rid and not case_cid:
        rr = D.one('SELECT campaign_id FROM %s WHERE id=?' % D.t('qt_rounds'), (rid,))
        case_cid = (rr or {}).get('campaign_id') or 0
    sub_where, sub_args = 'WHERE 1=1', []
    if rid:
        sub_where += ' AND e2.round_id=?'
        sub_args.append(rid)
    elif case_cid:
        sub_where += ' AND r2.campaign_id=?'
        sub_args.append(case_cid)
    dims = []
    for key, label, expr in (
            ('req_type', '需求类型', 'q.req_type'), ('module', '需求模块', 'q.module'),
            ('case_type', '用例类型', 'cs.case_type'), ('env', '测试环境', 'cs.test_env')):
        sql = ('SELECT COALESCE(NULLIF(%s, ""), "未填写") label, COUNT(*) total, '
               'SUM(CASE WHEN x.result="pass" THEN 1 ELSE 0 END) pass, '
               'SUM(CASE WHEN x.result="fail" THEN 1 ELSE 0 END) fail, '
               'SUM(CASE WHEN x.result="blocked" THEN 1 ELSE 0 END) blocked, '
               'SUM(CASE WHEN x.result IS NULL OR x.result="notrun" THEN 1 ELSE 0 END) notrun '
               'FROM %s cs LEFT JOIN %s p ON p.id=cs.point_id LEFT JOIN %s q ON q.id=cs.requirement_id '
               'LEFT JOIN (SELECT e.case_id, e.result FROM %s e WHERE e.id = (SELECT MAX(e2.id) FROM %s e2 '
               'JOIN %s r2 ON r2.id=e2.round_id %s AND e2.case_id=e.case_id)) x ON x.case_id=cs.id '
               'WHERE cs.deleted_at IS NULL %s GROUP BY label ORDER BY total DESC LIMIT 15'
               % (expr, D.t('qt_cases'), D.t('qt_points'), D.t('qt_requirements'), D.t('qt_executions'),
                  D.t('qt_executions'), D.t('qt_rounds'), sub_where,
                  'AND cs.campaign_id=?' if case_cid else ''))
        args2 = list(sub_args) + ([case_cid] if case_cid else [])
        rows = D.q(sql, args2)
        for row in rows:
            row['executed'] = row['total'] - row['notrun']
            row['rate'] = round(row['pass'] * 100.0 / row['executed'], 1) if row['executed'] else 0
        bars = charts.bars([(row['label'], row['total'], '已执行 %d / 通过 %d' % (row['executed'], row['pass'] or 0))
                            for row in rows])
        dims.append({'key': key, 'label': label, 'rows': rows, 'bars': bars,
                     'total': sum(row['total'] for row in rows),
                     'executed': sum(row['executed'] for row in rows),
                     'pass': sum(row['pass'] or 0 for row in rows)})
    return render_template('qt_analytics.html', **_ctx(page='analytics', camps=camps, rounds=rounds, cid=cid, rid=rid,
                                                       total=total, agg=agg, rate=rate, donut=donut,
                                                       fail_bars=fail_bars, exec_bars=exec_bars,
                                                       defect_donut=defect_donut, defect_prod_bars=defect_prod_bars,
                                                       dagg=dagg, round_rows=round_rows,
                                                       dims=dims))


@blueprint.route('/library/audit')
def library_audit():
    if not D.is_admin() and not D.can_edit_library():
        return _deny('只有管理员或被授权的用例库维护人可以查看操作留痕')
    action = (request.args.get('type') or '').strip()
    operator = (request.args.get('operator') or '').strip()
    rows = D.library_audit_logs(limit=300, action=action, operator=operator)
    users = D.q('SELECT username, display_name FROM %s ORDER BY username' % D.t('qt_members'))
    return render_template('qt_library_audit.html', **_ctx(page='library', rows=rows,
                                                          item_type=action, operator=operator,
                                                          users=users, verify=None))


@blueprint.route('/library/audit/verify', methods=['POST'])
def library_audit_verify():
    if not D.is_admin() and not D.can_edit_library():
        return _deny('只有管理员或被授权的用例库维护人可以校验留痕')
    ok, checked, bad_id, detail = D.verify_library_audit()
    D.audit_library('audit', 0, 'verify', before=None, after={'ok': ok, 'checked': checked},
                    reason='人工校验用例库留痕哈希链')
    rows = D.library_audit_logs(limit=300)
    users = D.q('SELECT username, display_name FROM %s ORDER BY username' % D.t('qt_members'))
    return render_template('qt_library_audit.html', **_ctx(page='library', rows=rows,
                                                          item_type='', operator='',
                                                          users=users,
                                                          verify={'ok': ok, 'checked': checked,
                                                                  'bad_id': bad_id, 'detail': detail}))


# ==================== 设置 ====================
@blueprint.route('/settings')
def settings():
    # v17.8.3.2：成员名单只对能改角色的人下发，普通测试员/访客不再拿到全量账号。
    users = []
    if D.is_admin():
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
            u['library_editor'] = 1 if u['role'] in ('admin', 'platform_admin') else int((mem.get(u['username']) or {}).get('library_editor') or 0)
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
    products = sorted({r['product_code'] for r in D.q(
        'SELECT DISTINCT product_code FROM %s WHERE COALESCE(product_code,"")<>""' % D.t('qt_cases'))
        if r['product_code']})
    stats['library_editors'] = sum(1 for u in users if u.get('library_editor'))
    stats['library_audit'] = D.scalar('SELECT COUNT(*) FROM %s' % D.t('qt_library_audit'))
    return render_template('qt_settings.html', **_ctx(page='settings', users=users, migrations=migrations,
                                                       stats=stats, products=products,
                                                       modules=D.module_list(include_disabled=True),
                                                       audit_rows=(D.library_audit_logs(limit=8) if (D.is_admin() or D.can_edit_library()) else [])))


@blueprint.route('/settings/modules/save', methods=['POST'])
def settings_module_save():
    if not D.is_admin():
        # 普通成员在设置页提交模块申请，管理员确认后才进入可选字典。
        _mid, msg = D.request_module(request.form, D.my_name())
        flash(msg or '模块申请已提交，等待管理员确认', 'error' if msg and '请勿' in msg else 'success')
        return redirect(url_for('dept_testing.settings'))
    mid, msg = D.save_module(request.form, _as_int(request.form.get('module_id') or 0), D.my_name())
    if msg:
        flash(msg, 'error')
    else:
        flash('用例模块已保存', 'success')
    return redirect(url_for('dept_testing.settings'))


@blueprint.route('/settings/modules/<int:module_id>/decide', methods=['POST'])
def settings_module_decide(module_id):
    if not D.is_admin():
        return _deny('只有测试管理员可以审批模块申请')
    action = (request.form.get('decision') or '').strip()
    ok, msg = D.decide_module(module_id, action, D.my_name())
    flash(msg or '模块申请已处理', 'success' if ok else 'error')
    return redirect(url_for('dept_testing.settings'))


@blueprint.route('/settings/modules/<int:module_id>/toggle', methods=['POST'])
def settings_module_toggle(module_id):
    if not D.is_admin():
        return _deny('只有测试管理员可以维护用例模块')
    ok, msg = D.toggle_module(module_id, D.my_name())
    flash(msg or '模块状态已切换', 'success' if ok else 'error')
    return redirect(url_for('dept_testing.settings'))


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
    return redirect(url_for('dept_testing.settings'))


@blueprint.route('/settings/library-editors', methods=['POST'])
def settings_library_editors():
    if not D.is_admin():
        return _deny('只有系统管理员可以授权用例库维护人')
    from app import get_db as main_db
    users = {dict(r)['username']: dict(r) for r in main_db().execute(
        'SELECT username, display_name, role FROM users WHERE COALESCE(deleted,0)=0').fetchall()}
    for name in request.form.getlist('username'):
        u = users.get(name)
        if not u:
            continue
        if u.get('role') in ('admin', 'platform_admin'):
            continue
        mem = D.one('SELECT * FROM %s WHERE username=?' % D.t('qt_members'), (name,)) or {}
        before = {'library_editor': int(mem.get('library_editor') or 0)}
        granted = 1 if request.form.get('lib_' + name) else 0
        role = (mem.get('qt_role') or ('user' if u.get('role') == 'user' else 'guest'))
        D.upsert_member(name, mem.get('display_name') or u.get('display_name') or '', role, granted)
        if before['library_editor'] != granted:
            D.audit_library('permission', 0, 'grant' if granted else 'revoke',
                            before=before, after={'library_editor': granted},
                            reason='系统管理员在部门测试设置页调整用例库维护权')
    flash('用例库维护授权已保存；被授权人可编辑、删除、复制用例，所有动作写入留痕', 'success')
    return redirect(url_for('dept_testing.settings'))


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
    return redirect(url_for('dept_testing.settings'))


@blueprint.route('/settings/export.zip')
def settings_export():
    """部门测试数据包：插件库 + 执行附件 + 产物，供单插件迁移/留档。"""
    if not D.is_admin():
        return _deny('只有测试管理员可以导出部门测试数据包')
    D.ensure()
    tmp_path = ''
    try:
        fd, tmp_path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        dst = sqlite3.connect(tmp_path)
        try:
            D.db().backup(dst)
        finally:
            dst.close()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
            z.write(tmp_path, 'dept_testing.db')
            root = _upload_root()
            for base, _dirs, files in os.walk(root):
                for fn in files:
                    fp = os.path.join(base, fn)
                    rel = os.path.relpath(fp, root)
                    z.write(fp, os.path.join('uploads', rel))
            z.writestr('README.txt',
                       '部门测试数据包\n'
                       '内容：dept_testing.db（SQLite 业务库）、uploads/（执行附件与产物）。\n'
                       '恢复：停止服务，用 dept_testing.db 覆盖 app/data/dept_testing.db，'
                       'uploads/ 内容放回 app/data/dept_testing_uploads/，重启服务。\n'
                       '平台全量备份与定时备份请在「平台管理 → 数据备份」操作。\n')
        buf.seek(0)
        name = '部门测试数据包_%s.zip' % datetime.now().strftime('%Y%m%d_%H%M%S')
        return send_file(buf, as_attachment=True, download_name=name, mimetype='application/zip')
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


WHITEPAPER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'whitepaper')


@blueprint.route('/whitepaper')
def whitepaper():
    return send_from_directory(WHITEPAPER_DIR, 'quality-testing-whitepaper.html')


@blueprint.route('/whitepaper/_shared/<path:filename>')
def whitepaper_asset(filename):
    """白皮书在线打开时的离线静态资源（mermaid 等）。"""
    return send_from_directory(os.path.join(WHITEPAPER_DIR, '_shared'), filename)


@blueprint.route('/whitepaper/download')
def whitepaper_download():
    return send_from_directory(WHITEPAPER_DIR, 'quality-testing-whitepaper.html',
                               as_attachment=True, download_name='版本测试系统白皮书.html')


# ==================== 测试产物归档 ====================
def _sha256_path(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _dedupe_artifact_file(path, sha):
    """相同 SHA256 的测试包只保留一份物理内容。

    用硬链接保留每个业务路径：数据库里的 stored_name 不变，下载、删除、
    备份恢复仍按原路径工作；同一内容只占一份磁盘。跨盘或文件系统不支持
    硬链接时静默保留副本，不影响业务。
    """
    if not sha or not os.path.isfile(path):
        return False
    try:
        rows = D.q('SELECT * FROM %s WHERE sha256=? ORDER BY id DESC LIMIT 50' % D.t('qt_artifacts'), (sha,))
        for a in rows:
            src = _artifact_path(a)
            if not os.path.isfile(src):
                continue
            try:
                if os.path.samefile(src, path) or os.path.getsize(src) != os.path.getsize(path):
                    continue
            except OSError:
                continue
            tmp = path + '.dedupe-link'
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
                os.link(src, tmp)
                os.replace(tmp, path)
                return True
            except OSError:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                return False
    except Exception:
        return False
    return False


def _bind_transfer_bundle(rid, bid):
    """转测单已存在时立即跟随新包，避免上传后还要手动回填。"""
    if D.transfer_of(rid):
        b = D.bundle_by_id(bid) or {}
        D.run('UPDATE %s SET bundle_id=?, software_version=?, updated_at=? WHERE round_id=?'
              % D.t('qt_transfers'), (bid, b.get('version_no') or '', D.now(), rid))


def _supersede_bundles(rid, keep_bid):
    rows = D.q('SELECT id FROM %s WHERE round_id=? AND status="有效" AND id!=?'
               % D.t('qt_transfer_bundles'), (rid, keep_bid))
    for x in rows:
        D.run('UPDATE %s SET status="已被替代", superseded_at=?, superseded_by=? WHERE id=?'
              % D.t('qt_transfer_bundles'), (D.now(), keep_bid, x['id']))


def _new_bundle(cid, rid, version_no, note='', external_link=''):
    bid = 0
    for attempt in range(5):
        try:
            bid = D.run('INSERT INTO %s(bundle_no, campaign_id, round_id, version_no, status, external_link, external_note, note, created_by, created_at) '
                        'VALUES (?,?,?,?,"有效",?,?,?,?,?)' % D.t('qt_transfer_bundles'),
                        (D.next_bundle_no(cid), cid, rid, version_no or '', external_link, '', note,
                         D.my_name(), D.now()))
            break
        except sqlite3.IntegrityError:
            # 并发上传撞到同一个流水号：回滚后重新取号，最多重试 5 次。
            D.db().rollback()
            if attempt == 4:
                raise
    _supersede_bundles(rid, bid)
    _bind_transfer_bundle(rid, bid)
    return D.bundle_by_id(bid)


def _bundle_from_existing_artifacts(rid):
    """兼容 v17.8.0.0 及更早的存量数据：把本轮已有的版本包补登记成一个转测包。"""
    r = _round_or_404(rid)
    if not r:
        return None
    rows = D.q('SELECT * FROM %s WHERE round_id=? AND category="发布版本包" AND (bundle_id=0 OR bundle_id IS NULL) ORDER BY id'
               % D.t('qt_artifacts'), (rid,))
    if not rows:
        return None
    b = _new_bundle(r['campaign_id'], rid, r['version_no'] or '', note='由历史版本包自动补登记')
    for i, a in enumerate(rows):
        path = _artifact_path(dict(a))
        sha = a.get('sha256') or ''
        if not sha and os.path.exists(path):
            try:
                sha = _sha256_path(path)
            except OSError:
                sha = ''
        D.run('UPDATE %s SET bundle_id=?, sha256=?, is_primary=?, file_role=? WHERE id=?'
              % D.t('qt_artifacts'), (b['id'], sha, 1 if i == 0 else 0,
                                      '主包' if i == 0 else '配套文件', a['id']))
        if i == 0:
            D.run('UPDATE %s SET primary_artifact_id=? WHERE id=?' % D.t('qt_transfer_bundles'),
                  (a['id'], b['id']))
    _bind_transfer_bundle(rid, b['id'])
    return D.bundle_by_id(b['id'])


def _round_bundle_for_order(rid):
    """转测单只认一个本轮有效包；没有就尝试从历史产物补登记。"""
    b = D.active_bundle(rid)
    if b and b.get('status') == '有效':
        return b
    return _bundle_from_existing_artifacts(rid)


def _artifact_root():
    return os.path.join(_upload_root(), 'artifacts')


def _artifact_path(a):
    sub = str(a.get('campaign_id') or 0)
    if a.get('round_id'):
        sub = os.path.join(sub, str(a['round_id']))
    return os.path.join(_artifact_root(), sub, a['stored_name'])


def _artifact_ajax_fragment(fn):
    """被测文件上传走局部刷新：正常/失败都用同一套 JSON 回包，页面只换「被测文件」这一块。"""
    from functools import wraps

    @wraps(fn)
    def wrapper(cid):
        resp = fn(cid)
        if not _wants_ajax():
            return resp
        code = getattr(resp, 'status_code', 200)
        if 300 <= code < 400:
            picked = get_flashed_messages(with_categories=True) or [('success', '已完成')]
            level, msg = picked[-1][0], picked[-1][1]
            return jsonify(ok=(level == 'success'), msg=msg, level=level,
                           html=_bundle_grid_html(cid))
        return resp
    return wrapper


def _bundle_grid_html(cid, rid=None):
    """重新渲染「被测文件 / 转测包」卡片内的文件区，供局部刷新替换。"""
    c = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_campaigns'), (cid,))
    if rid is None:
        try:
            rid = _as_int(request.form.get('round_id') or 0)
        except (TypeError, ValueError):
            rid = 0
    if not rid:
        rid = 0
    from . import qt_lean as _QL
    bundle, files, history, _primary = _QL._bundle_context(rid)
    r = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_rounds'), (rid,)) if rid else None
    can_scope = bool(r and r['status'] not in ('已完成', '已归档') and
                     (_QL._is_test_owner(c)))
    return render_template('_bundle_grid.html', bundle=bundle, bundle_files=files,
                           bundle_history=history, can_scope=can_scope, camp=c, round=r)


@blueprint.route('/campaigns/<int:cid>/artifacts', methods=['POST'])
@_artifact_ajax_fragment
def artifact_upload(cid):
    c = _campaign_or_404(cid)
    if not _can_prepare_task(c):
        return _deny()
    files = [f for f in (request.files.getlist('file') + request.files.getlist('files')) if f and f.filename]
    try:
        rid = _as_int(request.form.get('round_id') or 0)
    except (TypeError, ValueError):
        rid = 0
    if rid and not D.one('SELECT 1 FROM %s WHERE id=? AND campaign_id=?' % D.t('qt_rounds'), (rid, cid)):
        flash('迭代不属于当前任务', 'error')
        return _next_url(url_for('dept_testing.campaign_detail', cid=cid, tab='artifacts'))
    category = (request.form.get('category') or ARTIFACT_CATEGORIES[0]).strip()
    if category not in ARTIFACT_CATEGORIES:
        category = ARTIFACT_CATEGORIES[0]
    note = (request.form.get('note') or '').strip()
    external_link = (request.form.get('external_link') or '').strip()

    # 被测文件必须挂在具体迭代下：系统才能自动继承版本、生成转测包编号并绑定转测单。
    if category == '发布版本包' and not rid:
        flash('被测文件必须挂到具体迭代：请进入迭代的「转测单」上传，系统会自动生成转测包编号', 'error')
        return _next_url(url_for('dept_testing.campaign_detail', cid=cid, tab='artifacts'))
    if category == '发布版本包' and external_link and not re.match(r'^https?://', external_link, re.I):
        flash('外部获取链接必须以 http:// 或 https:// 开头', 'error')
        return _next_url(url_for('dept_testing.round_detail', rid=rid, tab='order'))

    if not files and not (category == '发布版本包' and external_link):
        flash('请选择要归档的产物文件', 'error')
        return _next_url(url_for('dept_testing.campaign_detail', cid=cid, tab='artifacts'))

    valid, skipped = [], 0
    for fs in files:
        if _size(fs) > MAX_ARTIFACT_SIZE:
            skipped += 1
        else:
            valid.append(fs)

    bundle = None
    if category == '发布版本包':
        r = _round_or_404(rid)
        mode = (request.form.get('bundle_mode') or 'new').strip()
        if mode == 'append':
            try:
                bid = _as_int(request.form.get('bundle_id') or 0)
            except (TypeError, ValueError):
                bid = 0
            bundle = D.bundle_by_id(bid)
            if not bundle or bundle.get('round_id') != rid or bundle.get('status') != '有效':
                flash('要追加的转测包不存在、不属于本迭代，或已被替代；请新建一个转测包', 'error')
                return _next_url(url_for('dept_testing.round_detail', rid=rid, tab='order'))
            if not valid:
                flash('追加文件不能为空，或文件超过 200MB', 'error')
                return _next_url(url_for('dept_testing.round_detail', rid=rid, tab='order'))
        else:
            if not valid and not external_link:
                flash('请选择被测文件，或填写外部获取链接', 'error')
                return _next_url(url_for('dept_testing.round_detail', rid=rid, tab='order'))
            bundle = _new_bundle(cid, rid, r['version_no'] or '', note, external_link)
            if not valid:
                flash('已登记外部转测包 %s：版本 %s，未托管文件，链接 %s'
                      % (bundle['bundle_no'], bundle['version_no'] or '-', external_link), 'success')
                next_url = (request.form.get('next') or '').strip()
                if next_url.startswith('/') and not next_url.startswith('//'):
                    return redirect(next_url)
                return redirect(url_for('dept_testing.round_detail', rid=rid, tab='order'))
    else:
        folder = os.path.join(_artifact_root(), str(cid), str(rid)) if rid else os.path.join(_artifact_root(), str(cid))
        os.makedirs(folder, exist_ok=True)

    saved = 0
    if bundle:
        folder = os.path.join(_artifact_root(), str(cid), str(rid))
    os.makedirs(folder, exist_ok=True)
    for fs in valid:
        seq = D.scalar('SELECT COUNT(*) FROM %s WHERE campaign_id=?' % D.t('qt_artifacts'), (cid,)) + 1
        ext = os.path.splitext(fs.filename)[1][:16]
        stored = '%s_%s_%s%s' % (datetime.now().strftime('%Y%m%d%H%M%S'), seq, uuid.uuid4().hex[:6], ext)
        path = os.path.join(folder, stored)
        fs.save(path)
        sha = _sha256_path(path)
        _dedupe_artifact_file(path, sha)
        if bundle:
            has_primary = D.scalar('SELECT COUNT(*) FROM %s WHERE bundle_id=? AND is_primary=1'
                                   % D.t('qt_artifacts'), (bundle['id'],))
            is_primary = 0 if has_primary else 1
            role = '主包' if is_primary else '配套文件'
            aid = D.run('INSERT INTO %s(campaign_id, round_id, bundle_id, category, title, file_name, stored_name, '
                        'size, sha256, is_primary, file_role, note, uploaded_by, uploaded_at) '
                        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_artifacts'),
                        (cid, rid, bundle['id'], category, fs.filename, fs.filename, stored,
                         os.path.getsize(path), sha, is_primary, role, note, D.my_name(), D.now()))
            if is_primary:
                D.run('UPDATE %s SET primary_artifact_id=? WHERE id=?' % D.t('qt_transfer_bundles'),
                      (aid, bundle['id']))
            _bind_transfer_bundle(rid, bundle['id'])
        else:
            D.run('INSERT INTO %s(campaign_id, round_id, category, title, file_name, stored_name, size, sha256, note, uploaded_by, uploaded_at) '
                  'VALUES (?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_artifacts'),
                  (cid, rid, category, fs.filename, fs.filename, stored, os.path.getsize(path), sha, note, D.my_name(), D.now()))
        saved += 1

    if bundle:
        flash('转测包 %s 已%s：版本 %s，%d 个文件%s'
              % (bundle['bundle_no'], '追加' if (request.form.get('bundle_mode') or '') == 'append' else '生成',
                 bundle['version_no'] or '-', saved, ('，%d 个超过 200MB 已跳过' % skipped) if skipped else ''),
              'success')
    else:
        flash('产物已归档 %d 个%s' % (saved, ('，%d 个超过 200MB 已跳过' % skipped) if skipped else ''), 'success')
    next_url = (request.form.get('next') or '').strip()
    if next_url.startswith('/') and not next_url.startswith('//'):
        return redirect(next_url)
    if rid and category == '发布版本包':
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='order'))
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='artifacts'))


@blueprint.route('/artifacts/<int:aid>/primary', methods=['POST'])
def artifact_primary(aid):
    a = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_artifacts'), (aid,))
    if not a or not a.get('bundle_id'):
        flash('这个文件不属于任何转测包', 'error')
        return redirect(url_for('dept_testing.campaigns'))
    c = _campaign_or_404(a['campaign_id'])
    if not _can_prepare_task(c):
        return _deny()
    D.run('UPDATE %s SET is_primary=0, file_role="配套文件" WHERE bundle_id=?' % D.t('qt_artifacts'),
          (a['bundle_id'],))
    D.run('UPDATE %s SET is_primary=1, file_role="主包" WHERE id=?' % D.t('qt_artifacts'), (aid,))
    D.run('UPDATE %s SET primary_artifact_id=? WHERE id=?' % D.t('qt_transfer_bundles'),
          (aid, a['bundle_id']))
    flash('已把「%s」设为该转测包的主包' % (a.get('title') or a.get('file_name')), 'success')
    rid = int(a.get('round_id') or 0)
    if (request.form.get('next') or '').strip():
        return _next_url(url_for('dept_testing.round_detail', rid=rid, tab='order') if rid else url_for('dept_testing.campaigns'))
    if rid:
        return redirect(url_for('dept_testing.round_detail', rid=rid, tab='order'))
    return redirect(url_for('dept_testing.campaign_detail', cid=a['campaign_id'], tab='artifacts'))


@blueprint.route('/artifacts/<int:aid>/download')
def artifact_download(aid):
    a = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_artifacts'), (aid,))
    if not a:
        flash('产物不存在', 'error')
        return redirect(url_for('dept_testing.campaigns'))
    path = _artifact_path(a)
    if not os.path.exists(path):
        flash('产物文件已丢失（可能被手工清理），记录仍保留', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=a['campaign_id'], tab='artifacts'))
    return send_file(path, as_attachment=True, download_name=a['file_name'] or a['stored_name'])


@blueprint.route('/artifacts/<int:aid>/delete', methods=['POST'])
def artifact_delete(aid):
    a = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_artifacts'), (aid,))
    if not a:
        flash('产物不存在', 'error')
        return redirect(url_for('dept_testing.campaigns'))
    c = _campaign_or_404(a['campaign_id'])
    if not _can_prepare_task(c):
        return _deny()
    bundle_id = int(a.get('bundle_id') or 0)
    try:
        path = _artifact_path(a)
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
    D.run('DELETE FROM %s WHERE id=?' % D.t('qt_artifacts'), (aid,))
    if bundle_id:
        b = D.bundle_by_id(bundle_id)
        left = D.bundle_files(bundle_id)
        if not left:
            D.run('DELETE FROM %s WHERE id=?' % D.t('qt_transfer_bundles'), (bundle_id,))
            D.run('UPDATE %s SET bundle_id=0, updated_at=? WHERE bundle_id=?' % D.t('qt_transfers'),
                  (D.now(), bundle_id))
        else:
            if a.get('is_primary') or (b and int(b.get('primary_artifact_id') or 0) == aid):
                D.run('UPDATE %s SET is_primary=0, file_role="配套文件" WHERE bundle_id=?' % D.t('qt_artifacts'),
                      (bundle_id,))
                D.run('UPDATE %s SET is_primary=1, file_role="主包" WHERE id=?' % D.t('qt_artifacts'),
                      (left[0]['id'],))
                D.run('UPDATE %s SET primary_artifact_id=? WHERE id=?' % D.t('qt_transfer_bundles'),
                      (left[0]['id'], bundle_id))
    flash('产物已删除', 'success')
    if (request.form.get('next') or '').strip():
        return _next_url(url_for('dept_testing.round_detail', rid=a['round_id'], tab='order') if a.get('round_id') else url_for('dept_testing.campaigns'))
    if a.get('round_id'):
        return redirect(url_for('dept_testing.round_detail', rid=a['round_id'], tab='order'))
    return redirect(url_for('dept_testing.campaign_detail', cid=a['campaign_id'], tab='artifacts'))


@blueprint.route('/campaigns/<int:cid>/artifacts/bundle')
def artifact_bundle(cid):
    c = _campaign_or_404(cid)
    if not c:
        return redirect(url_for('dept_testing.campaigns'))
    rid = request.args.get('round') or ''
    sql = 'SELECT * FROM %s WHERE campaign_id=?' % D.t('qt_artifacts')
    args = [cid]
    if rid.isdigit():
        sql += ' AND round_id=?'
        args.append(int(rid))
    rows = D.q(sql + ' ORDER BY id', args)
    if not rows:
        flash('没有可打包的产物', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='artifacts'))
    buf = io.BytesIO()
    used, missed = set(), 0
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for a in rows:
            path = _artifact_path(a)
            if not os.path.exists(path):
                missed += 1
                continue
            name = a['file_name'] or a['stored_name']
            base, ext = os.path.splitext(name)
            n = 1
            while name in used:
                n += 1
                name = '%s(%d)%s' % (base, n, ext)
            used.add(name)
            folder = re.sub(r'[\\/:*?"<>|]+', '-', a.get('category') or '其他')
            z.write(path, arcname='%s/%s' % (folder, name))
        z.writestr('产物清单.txt', '\n'.join(
            ['%s\t%s\t%s\t%s\t%s' % (a['category'], a['file_name'], _size_text(a['size']), a['uploaded_by'], a['uploaded_at'])
             for a in rows]))
    buf.seek(0)
    if missed:
        flash('%d 个产物文件已丢失，未打进压缩包' % missed, 'warning')
    name = '测试产物_%s_%s.zip' % (c.get('product_code') or 'QT', datetime.now().strftime('%Y%m%d'))
    return send_file(buf, as_attachment=True, download_name=name, mimetype='application/zip')


def _size_text(size):
    size = int(size or 0)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if size < 1024 or unit == 'GB':
            return ('%.2f %s' % (size, unit)) if unit != 'B' else ('%d B' % size)
        size /= 1024.0


# ==================== 追溯矩阵 ====================
def _latest_exec(cid, rid=0):
    if rid:
        rows = D.q('SELECT * FROM %s WHERE round_id=?' % D.t('qt_executions'), (rid,))
    else:
        rows = D.q('SELECT e.* FROM %s e WHERE e.id = (SELECT MAX(e2.id) FROM %s e2 JOIN %s r2 ON r2.id=e2.round_id '
                   'WHERE r2.campaign_id=? AND e2.case_id=e.case_id)'
                   % (D.t('qt_executions'), D.t('qt_executions'), D.t('qt_rounds')), (cid,))
    return {x['case_id']: x for x in rows}


def _trace_data(cid, rid=0, only_gap=False):
    reqs = sorted(D.task_requirements(cid), key=lambda x: (x.get('code') or '', x['id']))
    points = sorted(D.task_points(cid), key=lambda x: (x.get('requirement_id') or 0, x['id']))
    cases = sorted(D.task_cases(cid), key=lambda x: (x.get('requirement_id') or 0, x.get('point_id') or 0, x['id']))
    execs = _latest_exec(cid, rid)
    p_by_req, c_by_point, c_by_req = {}, {}, {}
    for p in points:
        p_by_req.setdefault(p.get('requirement_id') or 0, []).append(p)
    for cs in cases:
        if cs.get('point_id'):
            c_by_point.setdefault(cs['point_id'], []).append(cs)
        c_by_req.setdefault(cs.get('requirement_id') or 0, []).append(cs)
    rows = []
    covered_reqs = 0
    for req in reqs:
        rps = p_by_req.get(req['id'], [])
        rcs = c_by_req.get(req['id'], [])
        if rcs:
            covered_reqs += 1
        if not rps and not rcs:
            rows.append({'req': req, 'point': None, 'case': None, 'exec': None})
        for p in rps:
            pcs = c_by_point.get(p['id'], [])
            if not pcs:
                rows.append({'req': req, 'point': p, 'case': None, 'exec': None})
            for cs in pcs:
                rows.append({'req': req, 'point': p, 'case': cs, 'exec': execs.get(cs['id'])})
        no_point = [cs for cs in rcs if not cs.get('point_id') or (cs.get('point_id') not in {p['id'] for p in rps})]
        for cs in no_point:
            rows.append({'req': req, 'point': D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_points'), (cs.get('point_id') or 0,)),
                         'case': cs, 'exec': execs.get(cs['id'])})
    orphan = [cs for cs in cases if not cs.get('requirement_id') or cs.get('requirement_id') not in {r['id'] for r in reqs}]
    for cs in orphan:
        rows.append({'req': None, 'point': None, 'case': cs, 'exec': execs.get(cs['id'])})
    if only_gap:
        rows = [x for x in rows if not x['case'] or not x['exec'] or (x['exec'].get('result') or 'notrun') in ('fail', 'blocked', 'notrun')]
    for x in rows:
        x['result'] = ((x['exec'] or {}).get('result') or 'notrun')
    req_span, point_span = {}, {}
    for x in rows:
        if x['req']:
            req_span[x['req']['id']] = req_span.get(x['req']['id'], 0) + 1
        if x['req'] and x['point']:
            key = (x['req']['id'], x['point']['id'])
            point_span[key] = point_span.get(key, 0) + 1
    for x in rows:
        x['req_span'] = req_span.get((x['req'] or {}).get('id'), 0)
        x['point_span'] = point_span.get(((x['req'] or {}).get('id'), (x['point'] or {}).get('id')), 0)
    case_total = len(cases)
    case_exec = sum(1 for cs in cases if execs.get(cs['id']) and (execs[cs['id']].get('result') or 'notrun') != 'notrun')
    case_pass = sum(1 for cs in cases if execs.get(cs['id']) and execs[cs['id']].get('result') == 'pass')
    summary = {
        'reqs': len(reqs), 'reqs_covered': covered_reqs,
        'reqs_no_point': sum(1 for r in reqs if not p_by_req.get(r['id'])),
        'reqs_no_case': sum(1 for r in reqs if not c_by_req.get(r['id'])),
        'points': len(points), 'points_no_case': sum(1 for p in points if not c_by_point.get(p['id'])),
        'cases': case_total, 'cases_exec': case_exec, 'cases_pass': case_pass,
        'orphan_cases': len(orphan),
        'rate': round(case_pass * 100.0 / case_exec, 1) if case_exec else 0,
        'coverage': round(covered_reqs * 100.0 / len(reqs), 1) if reqs else 0,
    }
    return rows, summary


@blueprint.route('/campaigns/<int:cid>/trace')
def campaign_trace(cid):
    c = _campaign_or_404(cid)
    if not c:
        flash('任务不存在', 'error')
        return redirect(url_for('dept_testing.campaigns'))
    try:
        rid = _as_int(request.args.get('round') or 0)
    except (TypeError, ValueError):
        rid = 0
    only_gap = bool(request.args.get('gap'))
    rounds = D.q('SELECT * FROM %s WHERE campaign_id=? ORDER BY iteration_no DESC, id DESC' % D.t('qt_rounds'), (cid,))
    rows, summary = _trace_data(cid, rid, only_gap)
    return render_template('qt_trace.html', **_ctx(page='campaigns', c=c, rows=rows, summary=summary,
                                                  rounds=rounds, rid=rid, gap=only_gap))


@blueprint.route('/campaigns/<int:cid>/trace.xlsx')
def trace_export(cid):
    c = _campaign_or_404(cid)
    if not c:
        return redirect(url_for('dept_testing.campaigns'))
    try:
        rid = _as_int(request.args.get('round') or 0)
    except (TypeError, ValueError):
        rid = 0
    rows, _ = _trace_data(cid, rid, bool(request.args.get('gap')))
    labels = {'pass': '通过', 'fail': '不通过', 'blocked': '阻塞', 'notrun': '未执行'}
    data = _excel().build_sheet(
        ['需求编号', '需求标题', '需求类型', '模块', '测试点', '设计方法', '用例编号', '用例标题', '用例类型', '测试环境',
         '优先级', '最近结果', '执行人', '执行日期', '缺陷', '备注'],
        [[(x['req'] or {}).get('code') or '', (x['req'] or {}).get('title') or '',
          (x['req'] or {}).get('req_type') or '', (x['req'] or {}).get('module') or '',
          (x['point'] or {}).get('title') or '', (x['point'] or {}).get('design_method') or '',
          (x['case'] or {}).get('code') or '', (x['case'] or {}).get('title') or '',
          (x['case'] or {}).get('case_type') or '', (x['case'] or {}).get('test_env') or '',
          (x['case'] or {}).get('priority') or '', labels.get(x['result'], '未执行'),
          (x['exec'] or {}).get('executor') or '', (x['exec'] or {}).get('exec_date') or '',
          (x['exec'] or {}).get('bug_no') or '', (x['exec'] or {}).get('remark') or ''] for x in rows],
        '追溯矩阵')
    name = '追溯矩阵_%s_%s.xlsx' % (c.get('product_code') or 'QT', datetime.now().strftime('%Y%m%d'))
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ==================== 批量维护 ====================
BULK_FIELDS = {
    'requirement': ['priority', 'req_type', 'source', 'system_type', 'module', 'developer', 'tester'],
    'point': ['design_method', 'expected'],
    'case': ['priority', 'case_type', 'test_env'],
}


def _new_code(kind):
    return D.next_code(kind)


def _copy_requirement(cid, req):
    new_title = '%s（副本）' % (req['title'] or '')
    new_id = D.run('INSERT INTO %s(campaign_id, code, title, description, priority, req_type, source, system_type, module, '
                   'developer, tester, acceptance, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)'
                   % D.t('qt_requirements'),
                   (cid, _new_code('requirement'), new_title, req.get('description') or '', req.get('priority') or '中',
                    req.get('req_type') or '', req.get('source') or '', req.get('system_type') or '', req.get('module') or '',
                    req.get('developer') or '', req.get('tester') or '', req.get('acceptance') or '', D.now(), D.now()))
    p_new = {}
    for p in D.q('SELECT * FROM %s WHERE requirement_id=? AND campaign_id=? AND deleted_at IS NULL'
                 % D.t('qt_points'), (req['id'], cid)):
        p_new[p['id']] = D.run('INSERT INTO %s(campaign_id, code, requirement_id, title, design_method, expected, created_at, updated_at) '
                               'VALUES (?,?,?,?,?,?,?,?)' % D.t('qt_points'),
                               (cid, _new_code('point'), new_id, p['title'], p.get('design_method') or '',
                                p.get('expected') or '', D.now(), D.now()))
    n_case = 0
    for cs in D.q('SELECT * FROM %s WHERE requirement_id=? AND campaign_id=? AND deleted_at IS NULL'
                  % D.t('qt_cases'), (req['id'], cid)):
        D.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, case_type, test_env, '
              'precondition, steps, expected, review_status, created_at, updated_at) '
              'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,"draft",?,?)' % D.t('qt_cases'),
              (cid, _new_code('case'), cs.get('ref_code') or '', cs['title'], new_id,
               p_new.get(cs.get('point_id') or 0, 0), cs.get('priority') or '中', cs.get('case_type') or '',
               cs.get('test_env') or '', cs.get('precondition') or '', cs.get('steps') or '',
               cs.get('expected') or '', D.now(), D.now()))
        n_case += 1
    return 1 + len(p_new) + n_case


@blueprint.route('/campaigns/<int:cid>/bulk/<kind>', methods=['POST'])
def bulk_items(cid, kind):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    table = {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}.get(kind)
    if not table:
        flash('批量对象类型不合法', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid))
    ids = [int(x) for x in request.form.getlist('ids') if x.isdigit()]
    if not ids:
        flash('请先勾选要处理的行', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid,
                                tab={'requirement': 'reqs', 'point': 'points', 'case': 'cases'}[kind]))
    rows = D.q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NULL AND id IN (%s)'
               % (D.t(table), ','.join('?' * len(ids))), (cid,) + tuple(ids))
    action = (request.form.get('action') or '').strip()
    if action == 'update':
        fields = [f for f in BULK_FIELDS[kind] if (request.form.get(f) or '').strip()]
        if not fields:
            flash('批量修改至少要填写一个字段；留空的字段不会覆盖原值', 'error')
        else:
            sets = ', '.join('%s=?' % f for f in fields) + ', updated_at=?'
            for row in rows:
                D.run('UPDATE %s SET %s WHERE id=?' % (D.t(table), sets),
                      tuple((request.form.get(f) or '').strip() for f in fields) + (D.now(), row['id']))
                D.audit_library(kind, row['id'], 'bulk_update', before=row,
                                after=D.one('SELECT * FROM %s WHERE id=?' % D.t(table), (row['id'],)),
                                reason='测试资产批量修改')
            flash('已批量更新 %d 条' % len(rows), 'success')
    elif action == 'delete':
        for row in rows:
            _soft_delete(cid, kind, row['id'])
        flash('已把 %d 条移入回收站%s' % (len(rows), '（需求的测试点/用例一并移入）' if kind == 'requirement' else ''), 'success')
    elif action == 'submit_review' and kind == 'case':
        reviewers = [x.strip() for x in request.form.getlist('reviewers') if x.strip()]
        reviewers = list(dict.fromkeys(reviewers))
        valid_users = {u['username'] for u in _platform_users()}
        reviewers = [x for x in reviewers if x in valid_users]
        if not reviewers:
            flash('请选择至少一名有效评审人', 'error')
        else:
            n = 0
            for row in rows:
                if (row.get('review_status') or 'draft') not in ('draft', 'rejected'):
                    continue
                D.run('DELETE FROM %s WHERE case_id=?' % D.t('qt_case_reviewers'), (row['id'],))
                for rv in reviewers:
                    D.run('INSERT INTO %s(case_id, reviewer, decision, remark, created_at) VALUES (?,?,?,?,?)'
                          % D.t('qt_case_reviewers'), (row['id'], rv, 'pending', '', D.now()))
                D.run('UPDATE %s SET review_status=?, final_reviewed_at=NULL, updated_at=? WHERE id=?'
                      % D.t('qt_cases'), ('reviewing', D.now(), row['id']))
                D.run('INSERT INTO %s(case_id, action, operator, remark, created_at) VALUES (?,?,?,?,?)'
                      % D.t('qt_case_review_logs'), (row['id'], 'submit', D.me(), '批量提交评审', D.now()))
                n += 1
            flash('已提交 %d 条用例会签评审%s' % (n, '；已定稿或评审中的用例已跳过' if n < len(rows) else ''), 'success')
    elif action == 'copy':
        n = 0
        for row in rows:
            if kind == 'requirement':
                n += _copy_requirement(cid, row)
            elif kind == 'point':
                pid = D.run('INSERT INTO %s(campaign_id, code, requirement_id, title, design_method, expected, created_at, updated_at) '
                            'VALUES (?,?,?,?,?,?,?,?)' % D.t('qt_points'),
                            (cid, _new_code('point'), row.get('requirement_id') or 0, '%s（副本）' % row['title'],
                             row.get('design_method') or '', row.get('expected') or '', D.now(), D.now()))
                n += 1
                for cs in D.q('SELECT * FROM %s WHERE point_id=? AND campaign_id=? AND deleted_at IS NULL'
                              % D.t('qt_cases'), (row['id'], cid)):
                    D.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, case_type, '
                          'test_env, precondition, steps, expected, review_status, created_at, updated_at) '
                          'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,"draft",?,?)' % D.t('qt_cases'),
                          (cid, _new_code('case'), cs.get('ref_code') or '', cs['title'],
                           cs.get('requirement_id') or 0, pid, cs.get('priority') or '中', cs.get('case_type') or '',
                           cs.get('test_env') or '', cs.get('precondition') or '', cs.get('steps') or '',
                           cs.get('expected') or '', D.now(), D.now()))
                    n += 1
            else:
                new_id = D.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, case_type, '
                      'test_env, precondition, steps, expected, review_status, created_at, updated_at) '
                      'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,"draft",?,?)' % D.t('qt_cases'),
                      (cid, _new_code('case'), row.get('ref_code') or '', '%s（副本）' % row['title'],
                       row.get('requirement_id') or 0, row.get('point_id') or 0, row.get('priority') or '中',
                       row.get('case_type') or '', row.get('test_env') or '', row.get('precondition') or '',
                       row.get('steps') or '', row.get('expected') or '', D.now(), D.now()))
                D.audit_library('case', new_id, 'copy', before=row,
                                after=D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_cases'), (new_id,)),
                                reason='用例库批量复制')
                n += 1
        flash('已复制 %d 条（副本为草稿状态，编号自动重排）' % n, 'success')
    else:
        flash('批量动作不合法', 'error')
    _sync_campaign(cid)
    return redirect(url_for('dept_testing.campaign_detail', cid=cid,
                            tab={'requirement': 'reqs', 'point': 'points', 'case': 'cases'}[kind]))


def _soft_delete(cid, kind, item_id):
    table = {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}[kind]
    before = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=?' % D.t(table), (item_id, cid))
    D.run('UPDATE %s SET deleted_at=?, deleted_by=? WHERE id=? AND campaign_id=?' % D.t(table),
          (D.now(), D.me(), item_id, cid))
    if kind == 'case' and before:
        after = dict(before)
        after['deleted_at'] = D.now()
        after['deleted_by'] = D.me()
        D.audit_library('case', item_id, 'delete', before=before, after=after, reason='用例移入回收站')
    if kind == 'requirement':
        for child in ('qt_points', 'qt_cases'):
            D.run('UPDATE %s SET deleted_at=?, deleted_by=? WHERE requirement_id=? AND campaign_id=? AND deleted_at IS NULL'
                  % D.t(child), (D.now(), D.me(), item_id, cid))
    elif kind == 'point':
        D.run('UPDATE %s SET deleted_at=?, deleted_by=? WHERE point_id=? AND campaign_id=? AND deleted_at IS NULL'
              % D.t('qt_cases'), (D.now(), D.me(), item_id, cid))


# ==================== 彻底删除 / 回收站清空 ====================
def _purge_case(cid, case_id):
    before = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_cases'), (case_id,))
    execs = D.q('SELECT id FROM %s WHERE case_id=?' % D.t('qt_executions'), (case_id,))
    for e in execs:
        for a in D.q('SELECT * FROM %s WHERE exec_id=?' % D.t('qt_exec_attachments'), (e['id'],)):
            row = dict(a)
            row['round_id'] = D.scalar('SELECT round_id FROM %s WHERE id=?' % D.t('qt_executions'), (e['id'],)) or 0
            for path in (os.path.join(_upload_root(), str(row['round_id']), str(e['id']), row['stored_name']),
                         os.path.join(_legacy_upload_root(), str(row['round_id']), str(e['id']), row['stored_name'])):
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except OSError:
                    pass
        D.run('DELETE FROM %s WHERE exec_id=?' % D.t('qt_exec_attachments'), (e['id'],))
        D.run('DELETE FROM %s WHERE exec_id=?' % D.t('qt_defects'), (e['id'],))
        D.run('DELETE FROM %s WHERE exec_id=?' % D.t('qt_defect_mutes'), (e['id'],))
    D.run('DELETE FROM %s WHERE case_id=?' % D.t('qt_executions'), (case_id,))
    D.run('UPDATE %s SET case_id=0, point_id=0 WHERE case_id=?' % D.t('qt_defects'), (case_id,))
    for table in ('qt_iter_cases', 'qt_iter_exclusions'):
        D.run('DELETE FROM %s WHERE case_id=?' % D.t(table), (case_id,))
    D.run('DELETE FROM %s WHERE case_id=?' % D.t('qt_case_review_logs'), (case_id,))
    D.run('DELETE FROM %s WHERE case_id=?' % D.t('qt_case_reviewers'), (case_id,))
    D.run('DELETE FROM %s WHERE id=?' % D.t('qt_cases'), (case_id,))
    if before:
        D.audit_library('case', case_id, 'purge', before=before, after={'purged': True},
                        reason='用例彻底删除')


def _purge_item(cid, kind, item_id):
    if kind == 'case':
        _purge_case(cid, item_id)
        return
    if kind == 'point':
        for cs in D.q('SELECT id FROM %s WHERE point_id=? AND campaign_id=?' % D.t('qt_cases'), (item_id, cid)):
            _purge_case(cid, cs['id'])
        D.run('DELETE FROM %s WHERE id=? AND campaign_id=?' % D.t('qt_points'), (item_id, cid))
        return
    for cs in D.q('SELECT id FROM %s WHERE requirement_id=? AND campaign_id=?' % D.t('qt_cases'), (item_id, cid)):
        _purge_case(cid, cs['id'])
    D.run('DELETE FROM %s WHERE requirement_id=? AND campaign_id=?' % D.t('qt_points'), (item_id, cid))
    D.run('DELETE FROM %s WHERE id=? AND campaign_id=?' % D.t('qt_requirements'), (item_id, cid))
    D.run('UPDATE %s SET requirement_id=0 WHERE requirement_id=? AND campaign_id=?' % D.t('qt_defects'), (item_id, cid))


@blueprint.route('/campaigns/<int:cid>/<kind>/<int:item_id>/purge', methods=['POST'])
def item_purge(cid, kind, item_id):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    if kind not in ('requirement', 'point', 'case'):
        flash('对象类型不合法', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='trash'))
    row = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=?' % D.t(
        {'requirement': 'qt_requirements', 'point': 'qt_points', 'case': 'qt_cases'}[kind]), (item_id, cid))
    if not row:
        flash('对象不存在', 'error')
        return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='trash'))
    _purge_item(cid, kind, item_id)
    _sync_campaign(cid)
    flash('已彻底删除，不可恢复', 'success')
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='trash'))


@blueprint.route('/campaigns/<int:cid>/trash/empty', methods=['POST'])
def trash_empty(cid):
    c = _campaign_or_404(cid)
    if not c or not D.can_edit(c):
        return _deny()
    n = 0
    for kind, table in (('case', 'qt_cases'), ('point', 'qt_points'), ('requirement', 'qt_requirements')):
        for row in D.q('SELECT id FROM %s WHERE campaign_id=? AND deleted_at IS NOT NULL' % D.t(table), (cid,)):
            try:
                _purge_item(cid, kind, row['id'])
                n += 1
            except Exception:
                continue
    _sync_campaign(cid)
    flash('回收站已清空，彻底删除 %d 条' % n, 'success')
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='trash'))


@blueprint.route('/rounds/<int:rid>/delete', methods=['POST'])
def round_delete(rid):
    r = _round_or_404(rid)
    if not r:
        flash('迭代不存在', 'error')
        return redirect(url_for('dept_testing.campaigns'))
    c = r['campaign']
    if not c or not D.can_edit(c):
        return _deny()
    if (r.get('status') or '') in ('已完成', '已归档'):
        flash('这个迭代已有完成结论，执行记录、缺陷和报告是发布证据，不能删除。'
              '发布后发现问题请在任务页新建回归轮；原轮次保留。', 'error')
        return redirect(url_for('dept_testing.task_detail', cid=r['campaign_id'], tab='exec', rid=rid))
    cid = r['campaign_id']
    # 附件文件
    for e in D.q('SELECT id FROM %s WHERE round_id=?' % D.t('qt_executions'), (rid,)):
        folder = os.path.join(_upload_root(), str(rid), str(e['id']))
        for f in (os.listdir(folder) if os.path.isdir(folder) else []):
            try:
                os.remove(os.path.join(folder, f))
            except OSError:
                pass
        try:
            if os.path.isdir(folder):
                os.rmdir(folder)
        except OSError:
            pass
    for a in D.q('SELECT * FROM %s WHERE round_id=?' % D.t('qt_artifacts'), (rid,)):
        try:
            path = _artifact_path(dict(a))
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
    D.run('DELETE FROM %s WHERE exec_id IN (SELECT id FROM %s WHERE round_id=?)'
          % (D.t('qt_exec_attachments'), D.t('qt_executions')), (rid,))
    D.run('DELETE FROM %s WHERE exec_id IN (SELECT id FROM %s WHERE round_id=?)'
          % (D.t('qt_defect_mutes'), D.t('qt_executions')), (rid,))
    D.run('DELETE FROM %s WHERE round_id=?' % D.t('qt_executions'), (rid,))
    D.run('DELETE FROM %s WHERE round_id=?' % D.t('qt_round_fix_defects'), (rid,))
    D.run('DELETE FROM %s WHERE round_id=?' % D.t('qt_defects'), (rid,))
    D.run('DELETE FROM %s WHERE round_id=?' % D.t('qt_reports'), (rid,))
    D.run('DELETE FROM %s WHERE round_id=?' % D.t('qt_artifacts'), (rid,))
    D.run('DELETE FROM %s WHERE round_id=?' % D.t('qt_transfer_bundles'), (rid,))
    D.run('DELETE FROM %s WHERE round_id=?' % D.t('qt_transfers'), (rid,))
    D.run('DELETE FROM %s WHERE round_id=?' % D.t('qt_iter_reqs'), (rid,))
    D.run('DELETE FROM %s WHERE round_id=?' % D.t('qt_iter_cases'), (rid,))
    D.run('DELETE FROM %s WHERE round_id=?' % D.t('qt_iter_exclusions'), (rid,))
    batch_ids = [b['id'] for b in D.q('SELECT id FROM %s WHERE round_id=?' % D.t('dt_batches'), (rid,))]
    for bid in batch_ids:
        # 不物理删批次：版本规划/归档可能引用过，改为作废留痕
        D.run('UPDATE %s SET status="已作废", conclusion="迭代已删除", round_id=0, updated_at=? WHERE id=?'
              % D.t('dt_batches'), (D.now(), bid))
        D.run('DELETE FROM %s WHERE batch_id=?' % D.t('dt_items'), (bid,))
    D.run('DELETE FROM %s WHERE id=?' % D.t('qt_rounds'), (rid,))
    _sync_campaign(cid)
    flash('迭代已删除%s' % ('；关联批次已标记为「已作废」' if batch_ids else ''), 'success')
    if (request.form.get('next') or '').strip():
        return _next_url(url_for('dept_testing.task_detail', cid=cid, tab='transfer'))
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='rounds'))


@blueprint.route('/campaigns/<int:cid>/delete', methods=['POST'])
def campaign_delete(cid):
    c = _campaign_or_404(cid)
    if not c:
        flash('任务不存在', 'error')
        return redirect(url_for('dept_testing.campaigns'))
    if not D.is_admin():
        return _deny('只有测试管理员可以彻底删除转测任务')
    done_round = D.one("SELECT id FROM %s WHERE campaign_id=? AND status IN ('已完成','已归档') LIMIT 1"
                       % D.t('qt_rounds'), (cid,))
    if done_round:
        flash('这个任务已经有完成的测试轮次，执行记录、缺陷和报告是发布证据，不能整任务删除。'
              '发布后要补测，请新建回归轮；误建任务请先走数据纠错，不要直接删证据。', 'error')
        return redirect(url_for('dept_testing.task_detail', cid=cid, tab='exec'))
    for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,)):
        rid = r['id']
        folder = os.path.join(_upload_root(), str(rid))
        for root, _dirs, files in os.walk(folder):
            for f in files:
                try:
                    os.remove(os.path.join(root, f))
                except OSError:
                    pass
        D.run('DELETE FROM %s WHERE exec_id IN (SELECT id FROM %s WHERE round_id=?)'
              % (D.t('qt_exec_attachments'), D.t('qt_executions')), (rid,))
        D.run('DELETE FROM %s WHERE exec_id IN (SELECT id FROM %s WHERE round_id=?)'
              % (D.t('qt_defect_mutes'), D.t('qt_executions')), (rid,))
        for bid in [b['id'] for b in D.q('SELECT id FROM %s WHERE round_id=?' % D.t('dt_batches'), (rid,))]:
            D.run('UPDATE %s SET status="已作废", conclusion="任务已删除", round_id=0, campaign_id=0, updated_at=? WHERE id=?'
                  % D.t('dt_batches'), (D.now(), bid))
            D.run('DELETE FROM %s WHERE batch_id=?' % D.t('dt_items'), (bid,))
    for a in D.q('SELECT * FROM %s WHERE campaign_id=?' % D.t('qt_artifacts'), (cid,)):
        try:
            path = _artifact_path(dict(a))
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
    case_ids = [r['id'] for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_cases'), (cid,))]
    for csid in case_ids:
        D.run('DELETE FROM %s WHERE case_id=?' % D.t('qt_case_review_logs'), (csid,))
        D.run('DELETE FROM %s WHERE case_id=?' % D.t('qt_case_reviewers'), (csid,))
    round_ids = [r['id'] for r in D.q('SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,))]
    if round_ids:
        marks = ','.join('?' * len(round_ids))
        rargs = tuple(round_ids)
        for table, col in (('qt_reports', 'round_id'), ('qt_executions', 'round_id'), ('qt_transfers', 'round_id'),
                           ('qt_iter_reqs', 'round_id'), ('qt_iter_cases', 'round_id'),
                           ('qt_iter_exclusions', 'round_id'), ('qt_artifacts', 'round_id')):
            D.run('DELETE FROM %s WHERE %s IN (%s)' % (D.t(table), col, marks), rargs)
    D.run('DELETE FROM %s WHERE campaign_id=?' % D.t('qt_requirements'), (cid,))
    D.run('DELETE FROM %s WHERE campaign_id=?' % D.t('qt_points'), (cid,))
    for table in ('qt_rounds', 'qt_cases', 'qt_defects', 'qt_artifacts', 'qt_transfer_bundles', 'qt_feedbacks',
                      'qt_release_note_drafts'):
        D.run('DELETE FROM %s WHERE campaign_id=?' % D.t(table), (cid,))
    D.run('DELETE FROM %s WHERE id=?' % D.t('qt_campaigns'), (cid,))
    flash('任务「%s」已彻底删除：数据、附件、产物一并清理；关联批次记为「已作废」' % c['name'], 'success')
    return redirect(url_for('dept_testing.campaigns'))


# ==================== 测试报告：模板变量 + HTML / Word ====================
REPORT_FORM_FIELDS = ('report_title', 'product_name', 'writer', 'reviewer',
                      'approver', 'env_desc', 'conclusion', 'risks', 'remark')


def _report_form(r):
    """报告模板变量：未保存过时用当前任务/迭代数据给默认值，不写库。"""
    raw = D.jloads(r.get('report_form'), {}) if isinstance(r.get('report_form'), str) else {}
    c = r.get('campaign') or {}
    version = (r.get('version_no') or r.get('name') or '').strip()
    product = (c.get('product_code') or '').strip()
    default_title = ('%s %s 测试报告' % (product, version)).strip()
    # 独立测试的轮次名本身就带产品代号，避免出现「NB2 NB2 …」这种重复前缀
    if product and version.startswith(product):
        default_title = '%s 测试报告' % version
    form = {k: (str(raw.get(k) or '')).strip() for k in REPORT_FORM_FIELDS}
    form['report_title'] = form['report_title'] or default_title
    form['product_name'] = form['product_name'] or (c.get('product_code') or '')
    form['writer'] = form['writer'] or D.my_name()
    form['conclusion'] = form['conclusion'] or (r.get('conclusion') or '')
    return form


def _report_form_from_request():
    return {k: (request.form.get(k) or '').strip() for k in REPORT_FORM_FIELDS}


def _has_report_form_input():
    return any((request.form.get(k) or '').strip() for k in REPORT_FORM_FIELDS)


def _save_report_form(rid, form=None):
    form = form or _report_form_from_request()
    D.run('UPDATE %s SET report_form=?, updated_at=? WHERE id=?' % D.t('qt_rounds'),
          (json.dumps(form, ensure_ascii=False), D.now(), rid))
    return form


def _transfer_signoff(order):
    """会签记录取数：与转测单页同一个来源，页面/HTML 报告/DOCX 三处口径一致。"""
    if not order:
        return []
    try:
        from plugins.dept_testing import qt_lean
        return qt_lean.transfer_signoff_history(order)
    except Exception:
        return []


def _round_report_data(rid):
    r = _round_or_404(rid)
    if not r:
        abort(404, description='这一轮测试已不存在，可能所属测试任务已被删除')
    c = r['campaign']
    if not c:
        abort(404, description='这一轮所属的测试任务已被删除')
    stats = D.round_stats(rid)
    case_ids = D.effective_case_ids(rid)
    cases = []
    if case_ids:
        marks = ','.join('?' * len(case_ids))
        cases = D.q('SELECT cs.*, CASE WHEN rq.demand_no IS NULL OR length(rq.demand_no)=0 THEN rq.code ELSE rq.demand_no END AS req_code, rq.title AS req_title FROM %s cs '
                    'LEFT JOIN %s rq ON rq.id=cs.requirement_id WHERE cs.id IN (%s) ORDER BY cs.requirement_id, cs.id'
                    % (D.t('qt_cases'), D.t('qt_requirements'), marks), tuple(case_ids))
    execs = {x['case_id']: x for x in D.q('SELECT * FROM %s WHERE round_id=?' % D.t('qt_executions'), (rid,))}
    defects = D.round_defects(rid)
    order = D.transfer_of(rid)
    return r, c, stats, cases, execs, defects, order


def _round_detail_rows(cases, execs):
    labels = {'pass': '通过', 'fail': '不通过', 'blocked': '阻塞', 'notrun': '未执行'}
    rows = []
    for cs in cases:
        e = execs.get(cs['id']) or {}
        result = e.get('result') or 'notrun'
        rows.append({
            'code': cs.get('code') or '-', 'title': cs.get('title') or '',
            'req_code': cs.get('req_code') or '-', 'priority': cs.get('priority') or '-',
            'case_type': cs.get('case_type') or '-', 'test_env': cs.get('test_env') or '-',
            'result': result, 'result_label': labels.get(result, '未执行'),
            'executor': e.get('executor') or '-', 'exec_date': e.get('exec_date') or '-',
            'actual': (e.get('actual') or e.get('remark') or ''), 'remark': e.get('remark') or '',
        })
    return rows


def _round_report_blocks(r, c, stats, cases, execs, defects, order, form):
    labels = {'pass': '通过', 'fail': '不通过', 'blocked': '阻塞', 'notrun': '未执行'}
    signoff = _transfer_signoff(order)
    case_map = {cs['id']: cs for cs in cases}
    def_by_exec = {}
    for d in defects:
        if d.get('exec_id'):
            def_by_exec.setdefault(d['exec_id'], []).append(d)
    detail = []
    for cs in cases:
        e = execs.get(cs['id']) or {}
        result = e.get('result') or 'notrun'
        detail.append([cs.get('code') or '-', cs.get('title') or '', cs.get('priority') or '-',
                       cs.get('case_type') or '-', cs.get('test_env') or '-', labels.get(result, '未执行'),
                       e.get('executor') or '-', e.get('exec_date') or '-',
                       '、'.join(D.defect_no(d['id']) for d in def_by_exec.get(e.get('id'), [])) or '-',
                       (e.get('actual') or '')[:180]])
    conclusion = form.get('conclusion') or r.get('conclusion') or '未填写'
    bundle = D.bundle_by_id(order.get('bundle_id')) or D.active_bundle(r['id'])
    bundle_files = D.bundle_files(bundle['id']) if bundle else []
    bundle_primary = next((x for x in bundle_files if x.get('is_primary')),
                          bundle_files[0] if bundle_files else None)
    blocks = [
        ('title', form.get('report_title') or ('%s %s 测试报告' % (c.get('product_code') or '', r['version_no'] or r['name']))),
        ('subtitle', '%s · 部门测试 · 生成时间 %s' % (c['name'], D.now())),
        ('h1', '一、基本信息'),
        ('kv', [('产品名称 / 所属任务', '%s / %s' % (form.get('product_name') or c.get('product_code') or '-', c['name'])),
                ('转测任务 / 目标版本', '%s / %s' % (c['name'], c.get('target_version') or '-')),
                ('测试迭代 / 迭代周期', '%s（第 %s 轮） / %s ~ %s' % (r['name'], r.get('iteration_no') or '-', r.get('start_date') or '—', r.get('end_date') or '—')),
                ('转测包编号 / 版本', '%s / %s' % ((bundle or {}).get('bundle_no') or '-', order.get('software_version') or r.get('version_no') or '-')),
                ('被测文件 / 指纹', '%s / %s' % ((bundle_primary or {}).get('file_name') or (bundle or {}).get('external_link') or '-',
                                              (bundle_primary or {}).get('sha256') or '-')),
                ('硬件型号', order.get('hw_sn') or '-'),
                ('测试环境', form.get('env_desc') or '-'),
                ('编写 / 审核 / 批准', '%s / %s / %s' % (form.get('writer') or '-', form.get('reviewer') or '-', form.get('approver') or '-')),
                ('迭代状态 / 完成时间', '%s / %s' % (r['status'], r.get('completed_at') or '-'))]),
        ('h1', '二、测试范围'),
        ('kv', [('新增设计', _order_block_display(order, c['id'], 'new_features', 'new_feature_req_ids')),
                ('回归缺陷', _order_block_display(order, c['id'], 'regression_defects')),
                ('基线功能', _order_block_display(order, c['id'], 'basic_features', 'basic_feature_req_ids')),
                ('重点关注', _order_block_display(order, c['id'], 'focus_points'))]),
        ('h1', '三、用例执行明细'),
        ('table', ['用例编号', '用例标题', '优先级', '用例类型', '测试环境', '测试结果', '执行人', '执行日期', '缺陷编号', '实际结果'],
         detail, [900, 2100, 700, 800, 800, 700, 800, 800, 800, 1200]),
        ('h1', '四、执行结果统计'),
        ('table', ['指标', '数量 / 比例'], [
            ['纳入用例', stats['case_total']], ['已执行', stats['executed']], ['未执行', stats['notrun']],
            ['通过', stats['pass']], ['不通过', stats['fail']], ['阻塞', stats['blocked']],
            ['执行进度', '%s%%' % stats['progress']], ['执行通过率', '%s%%' % stats['rate']],
            ['未关闭缺陷', stats['defects']]], [4600, 4700]),
        ('h1', '五、缺陷清单'),
        ('table', ['缺陷编号', '缺陷描述', '状态', '关联用例'],
         [[D.defect_no(d['id']), (d['description'] or '')[:220], d['status'],
           (case_map.get(d.get('case_id')) or {}).get('code') or '-'] for d in defects[:300]],
         [1400, 4800, 1200, 2000]),
        ('h1', '六、测试结论'),
        ('kv', [('测试结论', conclusion),
                ('风险与建议', form.get('risks') or '无'),
                ('备注', form.get('remark') or '无')]),
        # v17.11.5.0 附录第七节：会签记录与页面同源，退回作废的轮次也保留
        ('h1', '七、研发会签记录（附录）'),
    ]
    if signoff:
        signoff_rows = []
        for rnd in signoff:
            note = rnd['status_text']
            if rnd['is_current']:
                note += ' · 当前'
            if rnd['voided']:
                note += ' · 已作废（退回修改）'
            if not rnd['tasks']:
                signoff_rows.append(['第 %d 轮' % rnd['no'], '-', note, '-', '-'])
            for t in rnd['tasks']:
                signoff_rows.append(['第 %d 轮' % rnd['no'], t['assignee'], t['status_text'],
                                     t['comment'] or '-', t['completed_at'] or '待处理'])
        blocks.append(('table', ['轮次', '审批人', '结论', '意见', '时间'], signoff_rows,
                       [900, 2000, 1200, 3800, 2000]))
        blocks.append(('small', '口径：同一张转测单的全部会签轮次；会签通过后被接测人退回修改的轮次标注「已作废」，但仍作为本轮证据保留。'))
    else:
        blocks.append(('small', '本轮的转测单尚未发起研发会签。'))
    blocks.append(('small', '说明：本报告由「部门测试」插件按当前数据实时生成，统计口径与页面一致。'))
    if len(defects) > 300:
        blocks.insert(len(blocks) - 2, ('small', '缺陷较多，本报告仅列出前 300 条，完整清单请到缺陷库导出。'))
    return blocks


def _report_dir():
    path = os.path.join(_upload_root(), 'reports')
    os.makedirs(path, exist_ok=True)
    return path


def _archive_bytes(cid, rid, category, filename, data, note='系统生成', keep_history=False):
    """归档系统产物；keep_history=True 时同名历史版本不删除（总体报告/发布说明）。"""
    folder = os.path.join(_artifact_root(), str(cid), str(rid)) if rid else os.path.join(_artifact_root(), str(cid))
    os.makedirs(folder, exist_ok=True)
    filename = os.path.basename(filename or 'file')
    title = filename
    if not keep_history:
        for old in D.q('SELECT * FROM %s WHERE campaign_id=? AND round_id=? AND category=? AND title=?'
                       % D.t('qt_artifacts'), (cid, rid or 0, category, title)):
            try:
                old_path = _artifact_path(old)
                if os.path.exists(old_path):
                    os.remove(old_path)
            except Exception:
                pass
            D.run('DELETE FROM %s WHERE id=?' % D.t('qt_artifacts'), (old['id'],))
    seq = D.scalar('SELECT COUNT(*) FROM %s WHERE campaign_id=?' % D.t('qt_artifacts'), (cid,)) + 1
    ext = os.path.splitext(filename)[1][:16]
    stored = '%s_%s%s' % (datetime.now().strftime('%Y%m%d%H%M%S%f'), seq, ext)
    with open(os.path.join(folder, stored), 'wb') as f:
        f.write(data)
    aid = D.run('INSERT INTO %s(campaign_id, round_id, category, title, file_name, stored_name, size, note, uploaded_by, uploaded_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?)' % D.t('qt_artifacts'),
                (cid, rid or 0, category, title, filename, stored, len(data), note, D.my_name(), D.now()))
    return aid


def _record_campaign_history(table, cid, artifact_id, title):
    if not artifact_id:
        return
    a = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_artifacts'), (artifact_id,))
    if not a:
        return
    D.run('INSERT INTO %s(campaign_id, title, file_name, stored_name, artifact_id, size, generated_by, generated_at) '
          'VALUES (?,?,?,?,?,?,?,?)' % D.t(table),
          (cid, title, a.get('file_name') or '', a.get('stored_name') or '', artifact_id,
           a.get('size') or 0, a.get('uploaded_by') or D.my_name(), a.get('uploaded_at') or D.now()))


def _save_html_report(rid, cid, title, html_text):
    """每轮只保留一份「测试报告」：再次生成就覆盖，不再一条一条堆记录。

    历史版本的重复行（同一轮多份本地测试报告）在本次生成时一并清掉，
    避免报告页出现一串同名报告、点开还是空链接。
    """
    stored = '%s_%s.html' % (rid, datetime.now().strftime('%Y%m%d%H%M%S%f'))
    path = os.path.join(_report_dir(), stored)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(html_text)
    keep = None
    for rp in D.q('SELECT * FROM %s WHERE round_id=? ORDER BY id DESC' % D.t('qt_reports'), (rid,)):
        url = rp.get('url') or ''
        if not url.startswith('local:') or '_raw.html' in url:
            continue  # 外部链接登记、完成轮次自动生成的原始报告，各自独立保留
        if keep is None:
            keep = rp
            continue
        _drop_local_report(rp)
    if keep:
        _drop_local_report(keep, keep_row=True)
        D.run('UPDATE %s SET title=?, url=?, uploaded_by=?, uploaded_at=? WHERE id=?'
              % D.t('qt_reports'), (title, 'local:' + stored, D.my_name(), D.now(), keep['id']))
        rep_id = keep['id']
    else:
        rep_id = D.run('INSERT INTO %s(round_id, title, url, uploaded_by, uploaded_at) VALUES (?,?,?,?,?)'
                       % D.t('qt_reports'), (rid, title, '', D.my_name(), D.now()))
        D.run('UPDATE %s SET url=? WHERE id=?' % D.t('qt_reports'), ('local:' + stored, rep_id))
    _archive_bytes(cid, rid, '测试报告', title + '.html', html_text.encode('utf-8'), '系统生成的 HTML 测试报告')
    return stored, rep_id


def _drop_local_report(rp, keep_row=False):
    """删掉一条本地报告对应的文件；keep_row=False 时连记录一起删。"""
    url = (rp.get('url') or '')
    if url.startswith('local:'):
        path = os.path.join(_report_dir(), os.path.basename(url[6:]))
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
    if not keep_row:
        D.run('DELETE FROM %s WHERE id=?' % D.t('qt_reports'), (rp['id'],))


@blueprint.route('/rounds/<int:rid>/report/form', methods=['POST'])
def round_report_save(rid):
    r = _round_or_404(rid)
    if not r:
        return redirect(url_for('dept_testing.index'))
    if not D.can_edit_round(r):
        return _deny()
    _save_report_form(rid)
    flash('报告模板变量已保存；生成报告时会自动带上这些内容', 'success')
    return redirect(url_for('dept_testing.round_detail', rid=rid, tab='reports'))


@blueprint.route('/rounds/<int:rid>/report.html', methods=['GET', 'POST'])
def round_report_html(rid):
    r, c, stats, cases, execs, defects, order = _round_report_data(rid)
    form = _save_report_form(rid) if request.method == 'POST' and _has_report_form_input() else _report_form(r)
    detail_rows = _round_detail_rows(cases, execs)
    title = form.get('report_title') or ('%s 测试报告' % (r.get('version_no') or r['name']))
    html_text = render_template('qt_round_report.html', r=r, c=c, stats=stats, form=form,
                                order=order, defects=defects, detail_rows=detail_rows,
                                signoff=_transfer_signoff(order),
                                generated_at=D.now())
    _save_html_report(rid, c['id'], title, html_text)
    name = '测试报告_%s_%s.html' % (c.get('product_code') or 'QT',
                                   (r.get('version_no') or 'round%s' % rid).replace('/', '-'))
    return send_file(io.BytesIO(html_text.encode('utf-8')), as_attachment=False, download_name=name,
                     mimetype='text/html')


@blueprint.route('/rounds/<int:rid>/report.docx', methods=['GET', 'POST'])
def round_report_docx(rid):
    r, c, stats, cases, execs, defects, order = _round_report_data(rid)
    form = _save_report_form(rid) if request.method == 'POST' and _has_report_form_input() else _report_form(r)
    blocks = _round_report_blocks(r, c, stats, cases, execs, defects, order, form)
    data = DOCX.build(form.get('report_title') or ('%s 测试报告' % (r.get('version_no') or r['name'])), blocks)
    name = '测试报告_%s_%s.docx' % (c.get('product_code') or 'QT',
                                   (r.get('version_no') or 'round%s' % rid).replace('/', '-'))
    _archive_bytes(c['id'], rid, '测试报告', name, data, '系统生成的 Word 测试报告')
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                     mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')


@blueprint.route('/reports/<int:report_id>/file')
def report_file(report_id):
    rp = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_reports'), (report_id,))
    if not rp:
        flash('报告不存在', 'error')
        return redirect(url_for('dept_testing.campaigns'))
    url = rp.get('url') or ''
    # 兼容旧版 /quality_testing/rounds/<rid>/report.html 记录：旧地址已不存在，
    # 直接转到当前插件的同一轮次报告，不要让用户点开历史报告就吃 404。
    legacy = re.match(r'^/quality_testing/rounds/(\d+)/report\.html$', url)
    if legacy:
        return redirect(url_for('dept_testing.round_report_html', rid=int(legacy.group(1))))
    if not url.startswith('local:'):
        return redirect(url)
    path = os.path.join(_report_dir(), os.path.basename(url[6:]))
    if not os.path.exists(path):
        flash('报告文件已丢失，请重新生成', 'error')
        return redirect(request.referrer or url_for('dept_testing.campaigns'))
    safe_title = re.sub(r'[\\/:*?"<>|]+', '-', (rp.get('title') or 'report')).strip() or 'report'
    return send_file(path, as_attachment=(request.args.get('download') == '1'),
                     download_name=safe_title + '.html', mimetype='text/html')


def _campaign_report_data(cid):
    c = _campaign_or_404(cid)
    stats = D.campaign_stats(cid)
    rounds = D.q('SELECT * FROM %s WHERE campaign_id=? ORDER BY iteration_no, id' % D.t('qt_rounds'), (cid,))
    round_rows, total = [], {'case': 0, 'pass': 0, 'fail': 0, 'blocked': 0, 'notrun': 0, 'defects': 0}
    for r in rounds:
        st = D.round_stats(r['id'])
        r['stats'] = st
        round_rows.append([r['name'], r.get('version_no') or '-', r['status'], st['case_total'], st['pass'],
                           st['fail'], st['blocked'], st['notrun'], '%s%%' % st['rate'],
                           r.get('conclusion') or '-'])
        for k in ('case', 'pass', 'fail', 'blocked', 'notrun', 'defects'):
            total[k] += st['case_total' if k == 'case' else k]
    reqs = D.task_requirements(cid)
    execs = _latest_exec(cid)
    cases = D.task_cases(cid)
    by_req = {}
    for cs in cases:
        by_req.setdefault(cs.get('requirement_id') or 0, []).append(cs)
    req_rows = []
    for rq in reqs:
        rcs = by_req.get(rq['id'], [])
        res = {'pass': 0, 'fail': 0, 'blocked': 0, 'notrun': 0}
        for cs in rcs:
            e = execs.get(cs['id']) or {}
            # v17.9.44.0：历史导入可能留下 passed/failed、或界面中文值，先归一到结果码，
            # 否则报告生成会因未知键直接 500（KeyError: 'passed'）。
            _r = (e.get('result') or '').strip()
            _r = {'passed': 'pass', 'failed': 'fail', '通过': 'pass', '不通过': 'fail',
                  '阻塞': 'blocked', '待测试': 'notrun', '未执行': 'notrun'}.get(_r, _r)
            if _r not in res:
                _r = 'notrun'
            res[_r] += 1
        req_rows.append([rq['code'], rq['title'], rq.get('req_type') or rq.get('source') or '-', rq.get('module') or '-',
                         len(rcs), res['pass'], res['fail'], res['blocked'], res['notrun']])
    defects = D.q('SELECT d.*, r.version_no AS version_no, '
                  'COALESCE(NULLIF(d.product_code,""), NULLIF(c.product_code,""), '
                  'NULLIF(cs.product_code,""), "") AS prod_code '
                  'FROM %s d LEFT JOIN %s r ON r.id=d.round_id '
                  'LEFT JOIN %s c ON c.id=d.campaign_id LEFT JOIN %s cs ON cs.id=d.case_id '
                  'WHERE d.campaign_id=? ORDER BY d.id'
                  % (D.t('qt_defects'), D.t('qt_rounds'), D.t('qt_campaigns'), D.t('qt_cases')), (cid,))
    _pn = D.product_name_map()
    for d in defects:
        d['prod_label'] = _pn.get((d.get('prod_code') or '').strip()) or (d.get('prod_code') or '未关联')
    return c, stats, rounds, round_rows, total, req_rows, defects


def _campaign_report_blocks(c, stats, rounds, round_rows, total, req_rows, defects):
    blocks = [
        ('title', '%s 测试总结报告' % c['name']),
        ('subtitle', '%s · 部门测试 · 生成时间 %s' % (c.get('product_code') or '-', D.now())),
        ('kv', [('转测任务', c['name']), ('产品 / 目标版本', '%s / %s' % (c.get('product_code') or '-', c.get('target_version') or '-')),
                ('负责人 / 登记人', '%s / %s' % (c.get('owner') or '-', c.get('created_by') or '-')),
                ('迭代数 / 已完成', '%d / %d' % (stats['rounds'], stats['done_rounds'])),
                ('需求 / 用例', '%d / %d' % (stats['reqs'], stats['cases'])),
                ('未关闭缺陷', stats['open_defects'])]),
        ('h1', '一、迭代执行总览'),
        ('table', ['迭代', '版本', '状态', '用例', '通过', '不通过', '阻塞', '未执行', '通过率', '结论'],
         round_rows, [1700, 1000, 800, 700, 700, 750, 700, 750, 750, 1450]),
        ('h1', '二、需求覆盖与执行结果'),
        ('table', ['需求编号', '需求标题', '类型/来源', '模块', '用例', '通过', '不通过', '阻塞', '未执行'],
         req_rows, [1100, 3600, 1300, 1100, 700, 600, 700, 600, 700]),
        ('h1', '三、缺陷汇总'),
        ('p', '任务下共登记缺陷 %d 条，其中未关闭 %d 条。' % (len(defects), stats['open_defects'])),
        ('table', ['序号', '缺陷描述', '产品', '状态', '来源版本', '登记人', '登记时间'],
         [[i + 1, (d['description'] or '')[:180], d.get('prod_label') or '未关联', d['status'],
           D.scalar('SELECT version_no FROM %s WHERE id=?' % D.t('qt_rounds'), (d.get('round_id') or 0,)) or '-',
           d['created_by'], d['created_at']] for i, d in enumerate(defects[:200])],
         [500, 4200, 900, 800, 1100, 900, 1200]),
        ('h1', '四、结论与风险'),
        ('bullet', [
            '累计用例 %d 条，通过 %d 条，不通过 %d 条，阻塞 %d 条。' % (total['case'], total['pass'], total['fail'], total['blocked']),
            '未关闭缺陷 %d 条；发布前需确认遗留缺陷的处理意见。' % stats['open_defects'],
            '完成迭代 %d / %d，未完成迭代需说明原因与后续计划。' % (stats['done_rounds'], stats['rounds']),
        ]),
        ('small', '说明：本报告由「部门测试」插件按当前数据实时生成；单轮详细证据请使用迭代页的「测试报告」。'),
    ]
    return blocks


@blueprint.route('/campaigns/<int:cid>/report.html', methods=['GET', 'POST'])
def campaign_report_html(cid):
    if not _campaign_or_404(cid):
        flash('任务不存在', 'error')
        return redirect(url_for('dept_testing.campaigns'))
    c, stats, rounds, round_rows, total, req_rows, defects = _campaign_report_data(cid)
    title = '%s 测试总结报告' % c['name']
    html_text = render_template('qt_campaign_report.html', c=c, stats=stats, rounds=rounds,
                                round_rows=round_rows, req_rows=req_rows, defects=defects,
                                total=total, generated_at=D.now())
    release = next((r for r in rounds if r.get('is_release')), None)
    aid = _archive_bytes(cid, (release or {}).get('id', 0), '测试报告', title + '.html',
                         html_text.encode('utf-8'), '系统生成的任务总体测试报告', keep_history=True)
    _record_campaign_history('qt_campaign_reports', cid, aid, title)
    name = '测试总结_%s_%s.html' % (c.get('product_code') or 'QT', datetime.now().strftime('%Y%m%d%H%M'))
    return send_file(io.BytesIO(html_text.encode('utf-8')), as_attachment=True, download_name=name,
                     mimetype='text/html')


@blueprint.route('/campaigns/<int:cid>/report.docx', methods=['GET', 'POST'])
def campaign_report_docx(cid):
    if not _campaign_or_404(cid):
        flash('任务不存在', 'error')
        return redirect(url_for('dept_testing.campaigns'))
    c, stats, rounds, round_rows, total, req_rows, defects = _campaign_report_data(cid)
    blocks = _campaign_report_blocks(c, stats, rounds, round_rows, total, req_rows, defects)
    data = DOCX.build('%s 测试总结报告' % c['name'], blocks)
    name = '测试总结_%s_%s.docx' % (c.get('product_code') or 'QT', datetime.now().strftime('%Y%m%d'))
    release = next((r for r in rounds if r.get('is_release')), None)
    aid = _archive_bytes(cid, (release or {}).get('id', 0), '测试报告', name, data,
                         '系统生成的任务总体测试报告', keep_history=True)
    _record_campaign_history('qt_campaign_reports', cid, aid, '%s 测试总结报告' % c['name'])
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                     mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')


# ==================== 版本发布说明 ====================
RELEASE_NOTE_FIELDS = ('version_type', 'release_scope', 'overview',
                       'incompatibles', 'upgrade_notes', 'support_info')
RELEASE_NOTE_DEFAULTS = {
    'version_type': '正式版',
    'release_scope': '全量用户',
    'overview': '',
    'incompatibles': '',
    'upgrade_notes': ('1、建议升级前备份模组 NV 参数配置文件；\n'
                      '2、确认升级前版本号不低于 version20260715；\n'
                      '3、若升级后出现严重问题，请回滚至旧版本，并导入升级前备份的 NV 参数配置文件'),
    'support_info': ('联系人：谭富元\n联系方式：15696267872\n'
                     '邮箱地址：tanfy@chinasanet.com.cn'),
}


def _load_release_note_form(cid=None):
    form = dict(RELEASE_NOTE_DEFAULTS)
    if cid:
        draft = D.one('SELECT * FROM %s WHERE campaign_id=?' % D.t('qt_release_note_drafts'), (cid,))
        if draft:
            return {k: (draft.get(k) or '') for k in RELEASE_NOTE_FIELDS}
        sample = D.one('SELECT * FROM %s ORDER BY updated_at DESC, id DESC LIMIT 1'
                       % D.t('qt_release_note_drafts'))
        if sample:
            for k in ('upgrade_notes', 'support_info'):
                if (sample.get(k) or '').strip():
                    form[k] = sample[k]
    return form


def _release_note_form(cid=None, save=False):
    """读取/保存任务级发布说明草稿；只覆盖本次表单实际提交的字段。"""
    if request.method == 'POST' and any(k in request.form for k in RELEASE_NOTE_FIELDS):
        form = _load_release_note_form(cid)
        for k in RELEASE_NOTE_FIELDS:
            if k in request.form:
                form[k] = (request.form.get(k) or '').strip()
        if save and cid:
            _save_release_note_draft(cid, form)
        return form
    return _load_release_note_form(cid)


def _save_release_note_draft(cid, form):
    D.run('INSERT INTO %s(campaign_id, version_type, release_scope, overview, incompatibles, '
          'upgrade_notes, support_info, updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?) '
          'ON CONFLICT(campaign_id) DO UPDATE SET version_type=excluded.version_type, '
          'release_scope=excluded.release_scope, overview=excluded.overview, '
          'incompatibles=excluded.incompatibles, upgrade_notes=excluded.upgrade_notes, '
          'support_info=excluded.support_info, updated_by=excluded.updated_by, updated_at=excluded.updated_at'
          % D.t('qt_release_note_drafts'),
          (cid, form['version_type'], form['release_scope'], form['overview'], form['incompatibles'],
           form['upgrade_notes'], form['support_info'], D.my_name(), D.now()))


def _release_history(cid):
    """旧版发布说明附录：列出本任务历次已发布版本，供版本获取与追溯。"""
    return D.q('SELECT id, version_no, name, end_date, conclusion FROM %s '
               'WHERE campaign_id=? AND is_release=1 ORDER BY COALESCE(end_date,\'\') DESC, id DESC'
               % D.t('qt_rounds'), (cid,))


def _release_note_data(cid, form=None):
    c, stats, rounds, round_rows, total, req_rows, defects = _campaign_report_data(cid)
    release = next((r for r in rounds if r.get('is_release')), None)
    if not release and rounds:
        release = rounds[-1]
    # 新增功能 = 各迭代转测单勾选的「新增设计」并集；优化项 = 非新增设计需求（旧系统口径）
    new_ids = []
    regression_desc = []
    for r in rounds:
        order = D.transfer_of(r['id'])
        try:
            ids = [int(x) for x in D.jloads(order.get('new_feature_req_ids'), []) if str(x).isdigit()]
        except Exception:
            ids = []
        for oid in ids:
            if oid not in new_ids:
                new_ids.append(oid)
        # 问题修复 = 各迭代转测单勾选的回归缺陷并集（旧版按缺陷描述匹配）
        try:
            for no in D.jloads(order.get('regression_defect_nos'), []):
                no = str(no or '').strip()
                if no and no not in regression_desc:
                    regression_desc.append(no)
        except Exception:
            pass
    reqs = D.q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NULL ORDER BY code, id'
               % D.t('qt_requirements'), (cid,))
    req_map = {r['id']: r for r in reqs}
    new_reqs = [req_map[i] for i in new_ids if i in req_map]
    opt_reqs = [r for r in reqs if (r.get('source') or '') != '新增设计']
    if regression_desc:
        fix_set = {str(x).strip() for x in regression_desc}
        fixed = [d for d in defects if (d.get('description') or '').strip() in fix_set
                 or D.defect_no(d['id']) in fix_set]
    else:
        fixed = []
    opened = [d for d in defects if d.get('status') != '已解决']
    form = form or _release_note_form(cid, save=True)
    return c, stats, release, new_reqs, opt_reqs, fixed, opened, form


def _auto_archive_release(cid, rid):
    """标记发布时按旧系统口径自动归档：总体报告 + 发布说明 + 各迭代最新报告 + 执行附件总包。"""
    c, stats, rounds, round_rows, total, req_rows, defects = _campaign_report_data(cid)
    title = '%s 测试总结报告' % c['name']
    html_text = render_template('qt_campaign_report.html', c=c, stats=stats, rounds=rounds,
                                round_rows=round_rows, req_rows=req_rows, defects=defects,
                                total=total, generated_at=D.now())
    aid = _archive_bytes(cid, rid, '测试报告', title + '.html', html_text.encode('utf-8'),
                         '标记发布时自动生成的任务总体测试报告', keep_history=True)
    _record_campaign_history('qt_campaign_reports', cid, aid, title)
    info = ['总体报告']

    # 发布说明：有草稿/默认文案就生成一份，发布人之后重新生成会覆盖同名产物
    try:
        c2, s2, release, new_reqs, opt_reqs, fixed, opened, form = _release_note_data(
            cid, form=_release_note_form(cid, save=False))
        note_title = _release_note_title(c2, release)
        note_html = render_template('qt_release_note.html', c=c2, stats=s2, release=release,
                                    new_reqs=new_reqs, opt_reqs=opt_reqs, fixed=fixed,
                                    opened=opened, form=form, title=note_title, generated_at=D.now(),
                                    release_history=_release_history(cid))
        nid = _archive_bytes(cid, rid, '发布说明', note_title + '.html', note_html.encode('utf-8'),
                             '标记发布时自动生成的版本发布说明', keep_history=True)
        _record_campaign_history('qt_release_notes', cid, nid, note_title)
        info.append('发布说明')
    except Exception:
        pass

    # 每个迭代最新一份本地测试报告
    report_count = 0
    for r in rounds:
        rp = D.one('SELECT * FROM %s WHERE round_id=? ORDER BY uploaded_at DESC, id DESC LIMIT 1'
                   % D.t('qt_reports'), (r['id'],))
        url = (rp or {}).get('url') or ''
        if not url.startswith('local:'):
            continue
        path = os.path.join(_report_dir(), os.path.basename(url[6:]))
        if not os.path.exists(path):
            continue
        with open(path, 'rb') as f:
            data = f.read()
        name = ((rp.get('title') or r.get('version_no') or r['name']) + '.html').replace('/', '-')
        _archive_bytes(cid, r['id'], '测试报告', name, data, '标记发布时自动归集的迭代测试报告')
        report_count += 1
    if report_count:
        info.append('%d 份迭代报告' % report_count)

    # 执行附件总包：按迭代版本分目录
    rows = D.q('SELECT a.*, e.round_id, r.version_no, r.name AS round_name FROM %s a '
               'JOIN %s e ON e.id=a.exec_id JOIN %s r ON r.id=e.round_id '
               'WHERE r.campaign_id=? ORDER BY r.iteration_no, r.id, a.id'
               % (D.t('qt_exec_attachments'), D.t('qt_executions'), D.t('qt_rounds')), (cid,))
    files = []
    for a in rows:
        path = os.path.join(_upload_root(), str(a['round_id']), str(a['exec_id']), a['stored_name'])
        if os.path.exists(path):
            files.append((a, path))
    if files:
        buf = io.BytesIO()
        used = set()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
            for a, path in files:
                folder = (a.get('version_no') or a.get('round_name') or str(a['round_id'])).replace('/', '-')
                name = (a.get('original_name') or a.get('file_name') or 'file').replace('/', '-').replace('\\', '-')
                base, ext = os.path.splitext(name)
                arc = '%s/%s' % (folder, name)
                n = 1
                while arc in used:
                    n += 1
                    arc = '%s/%s(%d)%s' % (folder, base, n, ext)
                used.add(arc)
                z.write(path, arcname=arc)
            release_name = next((r.get('version_no') or r['name'] for r in rounds if r['id'] == rid), str(rid))
            z.writestr('清单.txt', '转测任务：%s\n发布版本：%s\n打包时间：%s\n附件总数：%d\n'
                       % (c['name'], release_name, D.now(), len(files)))
        buf.seek(0)
        name = '执行记录原始附件_%s.zip' % ((next((r.get('version_no') for r in rounds if r['id'] == rid), '') or c.get('target_version') or '').replace('/', '-'))
        _archive_bytes(cid, rid, '测试原始数据', name, buf.read(), '标记发布时自动打包的全部执行附件')
        info.append('执行附件包')
    return info


def _release_note_title(c, release):
    version = (release or {}).get('version_no') or c.get('target_version') or ''
    return ('%s %s 版本发布说明' % ((c.get('product_code') or '').strip(), version)).strip()


@blueprint.route('/campaigns/<int:cid>/release-note.draft', methods=['POST'])
def campaign_release_note_draft(cid):
    if not _campaign_or_404(cid):
        flash('任务不存在', 'error')
        return redirect(url_for('dept_testing.campaigns'))
    if not D.can_edit(_campaign_or_404(cid)):
        return _deny()
    form = _release_note_form(cid, save=True)
    flash('发布说明草稿已保存；下次打开会自动回填', 'success')
    return redirect(url_for('dept_testing.campaign_detail', cid=cid, tab='artifacts'))


@blueprint.route('/campaigns/<int:cid>/release-note.html', methods=['GET', 'POST'])
def campaign_release_note_html(cid):
    if not _campaign_or_404(cid):
        flash('任务不存在', 'error')
        return redirect(url_for('dept_testing.campaigns'))
    c, stats, release, new_reqs, opt_reqs, fixed, opened, form = _release_note_data(cid)
    title = _release_note_title(c, release)
    html_text = render_template('qt_release_note.html', c=c, stats=stats, release=release,
                                new_reqs=new_reqs, opt_reqs=opt_reqs, fixed=fixed, opened=opened, form=form,
                                title=title, generated_at=D.now(), release_history=_release_history(cid))
    aid = _archive_bytes(cid, (release or {}).get('id', 0), '发布说明', title + '.html',
                         html_text.encode('utf-8'), '系统生成的版本发布说明 HTML', keep_history=True)
    _record_campaign_history('qt_release_notes', cid, aid, title)
    name = '版本发布说明_%s_%s.html' % (c.get('product_code') or 'QT', datetime.now().strftime('%Y%m%d%H%M'))
    return send_file(io.BytesIO(html_text.encode('utf-8')), as_attachment=True, download_name=name,
                     mimetype='text/html')


@blueprint.route('/campaigns/<int:cid>/release-note.docx', methods=['GET', 'POST'])
def campaign_release_note_docx(cid):
    if not _campaign_or_404(cid):
        flash('任务不存在', 'error')
        return redirect(url_for('dept_testing.campaigns'))
    c, stats, release, new_reqs, opt_reqs, fixed, opened, form = _release_note_data(cid)
    title = _release_note_title(c, release)
    version = (release or {}).get('version_no') or c.get('target_version') or '-'
    blocks = [
        ('title', title),
        ('subtitle', '%s · 生成时间 %s' % (c['name'], D.now())),
        ('kv', [('产品名称', c.get('product_code') or '-'), ('版本号', version),
                ('版本类型', form['version_type']), ('发布范围', form['release_scope']),
                ('发布日期', D.today()), ('测试结论', (release or {}).get('conclusion') or '-')]),
        ('h1', '一、版本概述'),
        ('p', form['overview'] or '本次发布包含新增需求 %d 条、优化项 %d 条，修复缺陷 %d 条，遗留缺陷 %d 条。'
         % (len(new_reqs), len(opt_reqs), len(fixed), len(opened))),
        ('h1', '二、新增功能'),
        ('table', ['需求编号', '需求标题', '类型/来源', '模块'],
         [[r['code'], r['title'], r.get('req_type') or r.get('source') or '-', r.get('module') or '-'] for r in new_reqs]
         or [['-', '本版无新增功能', '-', '-']],
         [1400, 4400, 1600, 1600]),
        ('h1', '三、优化项'),
        ('table', ['需求编号', '需求标题', '来源', '模块'],
         [[r['code'], r['title'], r.get('source') or '-', r.get('module') or '-'] for r in opt_reqs]
         or [['-', '本版无优化项', '-', '-']],
         [1400, 4400, 1600, 1600]),
        ('h1', '四、问题修复'),
        ('table', ['缺陷编号', '缺陷描述', '状态', '来源版本'],
         [['BUG-%04d' % d['id'], (d['description'] or '')[:220], d['status'], d.get('version_no') or '-'] for d in fixed],
         [1200, 5400, 1000, 1400]),
        ('h1', '五、兼容性说明'),
        ('p', form['incompatibles'] or '未填写特殊兼容性限制。'),
        ('h1', '六、升级说明'),
        ('p', form['upgrade_notes'] or '无'),
        ('h1', '七、版本获取与技术支持'),
        ('p', form['support_info'] or '无'),
        ('h1', '八、已知问题'),
        ('table', ['缺陷编号', '缺陷描述', '状态', '来源版本'],
         [['BUG-%04d' % d['id'], (d['description'] or '')[:220], d['status'], d.get('version_no') or '-'] for d in opened]
         or [['-', '无遗留缺陷', '-', '-']], [1200, 5400, 1000, 1400]),
        ('small', '说明：版本号、需求、缺陷与测试结论来自部门测试当前数据；概述、兼容性、升级说明由发布人填写。'),
    ]
    data = DOCX.build(title, blocks)
    name = '版本发布说明_%s_%s.docx' % (c.get('product_code') or 'QT', version.replace('/', '-'))
    aid = _archive_bytes(cid, (release or {}).get('id', 0), '发布说明', name, data,
                         '系统生成的版本发布说明 Word', keep_history=True)
    _record_campaign_history('qt_release_notes', cid, aid, title)
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                     mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')


# ==================== 使用反馈 ====================
@blueprint.route('/feedbacks')
def feedbacks():
    status = request.args.get('status') or ''
    cid = request.args.get('campaign') or ''
    sql = ('SELECT f.*, c.name AS campaign_name FROM %s f LEFT JOIN %s c ON c.id=f.campaign_id WHERE 1=1'
           % (D.t('qt_feedbacks'), D.t('qt_campaigns')))
    args = []
    if status:
        sql += ' AND f.status=?'
        args.append(status)
    if cid:
        sql += ' AND f.campaign_id=?'
        args.append(cid)
    rows = D.q(sql + ' ORDER BY CASE f.status WHEN "待处理" THEN 0 ELSE 1 END, f.id DESC LIMIT 300', args)
    counts = {'待处理': D.scalar('SELECT COUNT(*) FROM %s WHERE status="待处理"' % D.t('qt_feedbacks')),
              '已处理': D.scalar('SELECT COUNT(*) FROM %s WHERE status="已处理"' % D.t('qt_feedbacks'))}
    counts['all'] = counts['待处理'] + counts['已处理']
    camps = D.q('SELECT id, name FROM %s ORDER BY id DESC' % D.t('qt_campaigns'))
    return render_template('qt_feedbacks.html', **_ctx(page='feedbacks', rows=rows, counts=counts, status=status,
                                                       cid=cid, camps=camps, categories=FEEDBACK_CATEGORIES))


@blueprint.route('/feedbacks/new', methods=['POST'])
def feedback_new():
    content = (request.form.get('content') or '').strip()
    if not content:
        flash('请填写反馈内容', 'error')
        return redirect(request.referrer or url_for('dept_testing.feedbacks'))
    category = (request.form.get('category') or FEEDBACK_CATEGORIES[0]).strip()
    if category not in FEEDBACK_CATEGORIES:
        category = FEEDBACK_CATEGORIES[0]
    cid = _as_int(request.form.get('campaign_id') or 0)
    rid = _as_int(request.form.get('round_id') or 0)
    D.run('INSERT INTO %s(campaign_id, round_id, category, content, page_path, contact, status, created_by, created_at, updated_at) '
          'VALUES (?,?,?,?,?,?,"待处理",?,?,?)' % D.t('qt_feedbacks'),
          (cid, rid, category, content[:4000], (request.form.get('page_path') or '')[:200],
           (request.form.get('contact') or '')[:100], D.my_name(), D.now(), D.now()))
    flash('反馈已提交，测试管理员会在「使用反馈」里处理', 'success')
    return redirect(request.referrer or url_for('dept_testing.feedbacks'))


def _feedback_or_404(fid):
    return D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_feedbacks'), (fid,))


@blueprint.route('/feedbacks/<int:fid>/update', methods=['POST'])
def feedback_update(fid):
    f = _feedback_or_404(fid)
    if not f:
        flash('反馈不存在', 'error')
        return redirect(url_for('dept_testing.feedbacks'))
    if not D.is_admin():
        return _deny('只有测试管理员可以回复或关闭反馈')
    status = (request.form.get('status') or f['status']).strip()
    if status not in FEEDBACK_STATUS:
        status = f['status']
    reply = (request.form.get('reply') or f.get('reply') or '').strip()
    D.run('UPDATE %s SET status=?, reply=?, replied_by=?, replied_at=?, updated_at=? WHERE id=?'
          % D.t('qt_feedbacks'), (status, reply, D.my_name(), D.now(), D.now(), fid))
    flash('反馈已更新', 'success')
    return redirect(url_for('dept_testing.feedbacks'))


@blueprint.route('/feedbacks/<int:fid>/delete', methods=['POST'])
def feedback_delete(fid):
    f = _feedback_or_404(fid)
    if not f:
        return redirect(url_for('dept_testing.feedbacks'))
    if not D.is_admin() and f.get('created_by') not in (D.me(), D.my_name()):
        return _deny('只能删除自己提交的反馈')
    D.run('DELETE FROM %s WHERE id=?' % D.t('qt_feedbacks'), (fid,))
    flash('反馈已删除', 'success')
    return redirect(url_for('dept_testing.feedbacks'))


@blueprint.route('/feedbacks/<int:fid>/to-defect', methods=['POST'])
def feedback_to_defect(fid):
    f = _feedback_or_404(fid)
    if not f:
        return redirect(url_for('dept_testing.feedbacks'))
    if not (D.is_admin() or D.role() == 'user'):
        return _deny('访客不能转缺陷')
    cid = f.get('campaign_id') or 0
    if cid:
        c = _campaign_or_404(cid)
        if not c or not D.can_edit(c):
            return _deny('只能转到自己有编辑权限的任务')
    did = D.run('INSERT INTO %s(campaign_id, round_id, requirement_id, case_id, bug_no, description, zentao_url, '
          'status, severity, priority, defect_type, environment, assignee, found_version, created_by, '
          'created_at, updated_at) VALUES (?,?,0,0,"",?,"","待修复","一般","P2","使用问题","内场",?,?,?,?,?)'
          % D.t('qt_defects'),
          (cid, f.get('round_id') or 0, '【来自反馈】' + (f['content'] or '')[:1000],
           (c.get('owner') if cid and c else ''), (c.get('target_version') if cid and c else ''),
           D.my_name(), D.now(), D.now()))
    bug_no = 'BUG-%s-%03d' % (datetime.now().strftime('%Y-%m%d'), did)
    D.run('UPDATE %s SET bug_no=? WHERE id=?' % D.t('qt_defects'), (bug_no, did))
    D.run('UPDATE %s SET status="已处理", reply=?, replied_by=?, replied_at=?, updated_at=? WHERE id=?'
          % D.t('qt_feedbacks'),
          ((f.get('reply') or '') + ('\n' if f.get('reply') else '') + '已转为缺陷登记', D.my_name(), D.now(), D.now(), fid))
    flash('已转为缺陷（状态：待修复），可到缺陷库补充禅道链接', 'success')
    return redirect(url_for('dept_testing.feedbacks'))


# ==================== 兼容：批次详情 ====================
@blueprint.route('/batches/<int:bid>')
def batch_detail_legacy(bid):
    """旧履历快照与外部导出里使用 /batches/<id>，统一转到批次详情。"""
    return redirect(url_for('dept_testing.batch_detail', bid=bid))


@blueprint.route('/batch/<int:bid>')
def batch_detail(bid):
    b = D.one('SELECT * FROM %s WHERE id=?' % D.t('dt_batches'), (bid,))
    if not b:
        flash('批次不存在', 'error')
        return redirect(url_for('dept_testing.index'))
    if b.get('round_id'):
        return redirect(url_for('dept_testing.round_detail', rid=b['round_id'], tab='exec'))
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
        limit = min(max(_as_int(request.args.get('limit') or 200), 1), 1000)
        offset = max(_as_int(request.args.get('offset') or 0), 0)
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


# ---------------------------------------------------------------- 全局搜索契约
def global_search(q, username):
    """质量任务/缺陷搜索；访客也按只读口径可搜，无查看权时返回空。"""
    q = (q or '').strip()
    if len(q) < 2 or not D.can_view():
        return []
    D.ensure()
    out = []
    _qc, _qa = listkit.like_any(q, ['name', 'product_code', 'target_version', 'description'])
    try:
        for c in D.q('SELECT id,name,product_code,target_version,status,owner FROM %s '
                     'WHERE %s ORDER BY id DESC LIMIT 6' % (D.t('qt_campaigns'), _qc),
                     tuple(_qa)):
            out.append({
                'type': '测试任务',
                'title': c['name'] or ('任务 #%s' % c['id']),
                'subtitle': ' · '.join(x for x in (
                    c.get('product_code') or '', c.get('target_version') or '',
                    c.get('status') or '', ('负责人 ' + c.get('owner')) if c.get('owner') else '') if x),
                'url': '/dept_testing/campaigns/%d' % c['id'],
            })
    except Exception:
        pass
    # v17.9.38：用例库也必须进全局搜索（此前只搜任务与缺陷，编号/标题搜不到用例）
    try:
        _cc, _ca = listkit.like_any(q, ['code', 'COALESCE(ref_code,"")', 'title', 'COALESCE(demand_no,"")'])
        for cs in D.q('SELECT id,code,title,campaign_id,product_code,review_status FROM %s '
                      'WHERE deleted_at IS NULL AND %s ORDER BY id DESC LIMIT 6'
                      % (D.t('qt_cases'), _cc), tuple(_ca)):
            _url = '/dept_testing/campaigns/%d?tab=cases#case-%d' % (cs['campaign_id'] or 0, cs['id'])
            if not cs['campaign_id']:
                _url = '/dept_testing/assets?q=%s' % quote(cs['code'] or cs['title'] or '', safe='')
            out.append({
                'type': '用例',
                'title': '%s %s' % (cs.get('code') or '', cs.get('title') or ''),
                'subtitle': ' · '.join(x for x in (
                    cs.get('product_code') or '', '评审：' + (cs.get('review_status') or 'draft')
                    if cs.get('review_status') else '') if x),
                'url': _url,
            })
    except Exception:
        pass
    try:
        _dc, _da = listkit.like_any(q, ['COALESCE(bug_no,"")', 'description'])
        for d in D.q('SELECT id,bug_no,description,status FROM %s '
                     'WHERE %s ORDER BY id DESC LIMIT 4' % (D.t('qt_defects'), _dc), tuple(_da)):
            out.append({
                'type': '缺陷',
                'title': (d.get('bug_no') or d.get('description') or ('BUG-%04d' % d['id'])),
                'subtitle': '状态：%s%s' % (d.get('status') or '—',
                                          (' · ' + (d.get('description') or '')[:50]) if d.get('description') else ''),
                'url': '/dept_testing/defects?q=%s' % quote(d.get('bug_no') or d.get('description') or '', safe=''),
            })
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- 工作台待办契约
def my_todos(db, username):
    """部门测试待办：转测确认 / 接测、用例会签、待修复缺陷。"""
    u = (username or '').strip()
    if not u:
        return []
    aliases = {u}
    try:
        r = db.execute('SELECT display_name FROM users WHERE username=?', (u,)).fetchone()
        if r and r['display_name']:
            aliases.add(r['display_name'])
    except Exception:
        pass
    try:
        D.ensure()
    except Exception:
        return []
    out = []
    # 1) 转测单双确认：待研发确认派给产品经理，待测试接收派给测试经理。
    try:
        rounds = D.q(
            'SELECT t.confirm_status, t.product_manager, t.test_manager, '
            '       r.id AS round_id, r.version_no, r.end_date, '
            '       c.id AS campaign_id, c.name AS campaign_name, c.product_code '
            'FROM %s t JOIN %s r ON r.id=t.round_id JOIN %s c ON c.id=r.campaign_id '
            'WHERE c.status="active" AND COALESCE(r.status,"") NOT IN ("已完成","已归档") '
            'ORDER BY r.id' % (D.t('qt_transfers'), D.t('qt_rounds'), D.t('qt_campaigns')))
    except Exception:
        rounds = []
    for r in rounds:
        status = (r.get('confirm_status') or '').strip()
        if status == '待研发确认':
            from .qt_lean import _product_owner
            owner = _product_owner(r.get('product_code')) or (r.get('product_manager') or '')
        else:
            owner = r.get('test_manager') or ''
        if status not in ('待研发确认', '待测试接收'):
            continue
        if owner.strip() not in aliases:
            continue
        action = '研发确认' if status == '待研发确认' else '测试接测'
        out.append({
            'id': r['round_id'],
            'title': '转测单 · %s' % (r.get('campaign_name') or r.get('version_no') or ''),
            'project': '部门测试 · %s' % (r.get('campaign_name') or ''),
            'code': r.get('version_no') or '',
            'action': action,
            'status': status,
            'todo': action,
            'due': r.get('end_date') or '',
            'days_left': None,
            'level': 'soon' if status == '待研发确认' else 'none',
            'url': '/dept_testing/tasks/%d?tab=transfer&rid=%d' % (
                r['campaign_id'] or 0, r['round_id'] or 0),
        })
    # 2) 待我会签的测试用例。
    try:
        marks = ','.join('?' * len(aliases))
        rows = D.q(
            'SELECT cr.case_id, cs.code, cs.title, cs.campaign_id, cs.review_status, '
            '       c.name AS campaign_name, c.product_code, c.target_version '
            'FROM %s cr JOIN %s cs ON cs.id=cr.case_id '
            'LEFT JOIN %s c ON c.id=cs.campaign_id '
            'WHERE cr.decision=? AND cr.reviewer IN (%s) '
            'AND cs.deleted_at IS NULL AND cs.review_status="reviewing" '
            'AND COALESCE(c.status,"active")="active" '
            'AND (cs.campaign_id=0 OR EXISTS ('
            '  SELECT 1 FROM %s r WHERE r.campaign_id=cs.campaign_id '
            '  AND COALESCE(r.status,"") NOT IN ("已完成","已归档"))) '
            'ORDER BY cr.id' % (D.t('qt_case_reviewers'), D.t('qt_cases'), D.t('qt_campaigns'),
                               marks, D.t('qt_rounds')),
            ('pending',) + tuple(aliases))
    except Exception:
        rows = []
    for r in rows:
        out.append({
            'id': r['case_id'],
            'title': '用例 %s %s' % (r.get('code') or '', r.get('title') or ''),
            'project': '部门测试 · %s' % (r.get('campaign_name') or ''),
            'code': r.get('code') or '',
            'action': '用例会签',
            'status': r.get('review_status') or '',
            'todo': '用例会签',
            'due': '',
            'days_left': None,
            'level': 'none',
            'url': '/dept_testing/campaigns/%d/cases/%d/review' % (r['campaign_id'] or 0, r['case_id']),
        })
    # 3) 我手上的缺陷：处理人看修复，验证人看待验证（v17.9.41.0 把验收人算进来）
    try:
        marks = ','.join('?' * len(aliases))
        bugs = D.q(
            'SELECT d.id, d.bug_no, d.title, d.description, d.status, d.severity, d.assignee, d.verifier, '
            '       c.name AS campaign_name, c.owner AS campaign_owner, rd.status AS round_status '
            'FROM %s d LEFT JOIN %s c ON c.id=d.campaign_id '
            'LEFT JOIN %s rd ON rd.id=d.round_id '
            'WHERE d.status<>"已关闭" AND (d.assignee IN (%s) OR d.verifier IN (%s) '
            '      OR (d.status="挂起" AND c.owner IN (%s))) '
            'ORDER BY d.id DESC LIMIT 40'
            % (D.t('qt_defects'), D.t('qt_campaigns'), D.t('qt_rounds'), marks, marks, marks),
            tuple(aliases) * 3)
    except Exception:
        bugs = []
    for b in bugs:
        st = (b.get('status') or '')
        is_assignee = (b.get('assignee') or '') in aliases
        # v17.10.0.1：原来“验证人是我且处理人也是我”时两个判断互相抵消，
        # 已解决的缺陷在两边都不出现，自己该验的那条彻底没人提醒。现在按状态优先判。
        is_ver = (b.get('verifier') or '') in aliases
        # v17.10.0.2：挂起中的缺陷对“任务负责人”也长显——不靠计时、不靠触发，
        # 只要还挂在挂起状态就一直躺在他的工作台里。计时类提醒看着聪明，
        # 但要跟事件时间、跨天边界、并发刷新对齐，长期维护成本高，这里走最简单的一条。
        is_task_owner = (b.get('campaign_owner') or '') in aliases
        frozen = (b.get('round_status') or '') in ('已完成', '已归档')
        if st == '已解决':
            if is_ver:
                act = '验证缺陷'
            elif is_assignee:
                continue  # 等着验证人看，处理人这里不再刷存在感
            else:
                act = '验证缺陷'
        elif frozen:
            # 轮次已完成：这条只能收尾，别再显示成“修复缺陷”，点进去也改不了
            act = '待收尾（轮次已完成）'
        elif st == '挂起':
            # 处理人/验证人看到的就是普通“挂起中”；只是任务负责人（不在这条流转里）时说明来源
            act = '挂起中' if (is_assignee or is_ver) else '挂起中（你负责的任务）'
        else:
            act = '修复缺陷' if is_assignee else '看着办'
        out.append({
            'id': b['id'],
            # 编号已经在 code 列单独展示，标题只放标题本身，避免“编号 编号 标题”重复
            'title': (b.get('title') or b.get('description') or ('缺陷 #%d' % b['id'])).split('\n')[0][:48],
            'project': '部门测试 · %s' % (b.get('campaign_name') or '缺陷'),
            'code': b.get('bug_no') or '',
            'action': act,
            'status': D.status_label(st),
            'todo': act,
            'due': '',
            'days_left': None,
            'level': 'none',
            'url': '/dept_testing/defects/%d' % b['id'],
        })
    # 4) 挂起到期提醒（v17.9.40.0）：挂起超过 30 天没动，在工作台提醒一次，别让缺陷悄悄死在挂起里。
    # v17.9.54.4：同一条缺陷原来会在第 3 段（挂起中）和第 4 段（挂起到期）各出现一次，
    # 待办总数与逾期数因此虚高（实测 24 → 25），使用者会以为有两条。这里改为按 id 就地升级
    # 第 3 段那一条（动作变「挂起到期」、标逾期），只追加第 3 段没列过的，不再重复计数。
    # v17.9.54.6：计时基准从 updated_at 改成「最近一次挂起/继续挂起」的时间。
    # 原来处理人写一句进展、或转派一次就把 updated_at 刷成现在，30 天计时被清零、红标消失，
    # 提醒等于可以被无限推后。现在只有真正挂起/续期才重新计时，评论与转派都不影响，
    # 提醒一直挂在工作台上，直到有人把它关掉、修完或者显式「继续挂起」。
    _hang_since = ('COALESCE((SELECT e.created_at FROM %s e WHERE e.defect_id=d.id '
                   'AND e.action IN ("hang","extend_hang") ORDER BY e.id DESC LIMIT 1), '
                   'd.updated_at)' % D.t('qt_defect_events'))
    try:
        marks = ','.join('?' * len(aliases))
        _hang_sql = (
            'SELECT d.id, d.bug_no, d.description, d.status, d.updated_at, '
            '       ' + _hang_since + ' AS hung_since, '
            '       CAST(julianday("now") - julianday(' + _hang_since + ') AS INTEGER) AS idle_days, '
            '       c.name AS campaign_name '
            'FROM %s d LEFT JOIN %s c ON c.id=d.campaign_id '
            'WHERE d.status="挂起" AND (d.assignee IN (%s) OR c.owner IN (%s)) '
            'AND ' + _hang_since + ' IS NOT NULL AND ' + _hang_since + '<>"" '
            'AND CAST(julianday("now") - julianday(' + _hang_since + ') AS INTEGER) >= 30 '
            'ORDER BY ' + _hang_since + ' LIMIT 20'
        ) % (D.t('qt_defects'), D.t('qt_campaigns'), marks, marks)
        hungs = D.q(_hang_sql, tuple(aliases) + tuple(aliases))
    except Exception:
        hungs = []
    _bug_seen = {}
    for _it in out:
        if str(_it.get('url') or '').startswith('/dept_testing/defects/'):
            _bug_seen[_it.get('id')] = _it
    for b in hungs:
        _title = '%s（已挂起 %d 天）' % ((b.get('description') or '')[:40], int(b.get('idle_days') or 30))
        _due = (b.get('hung_since') or b.get('updated_at') or '')[:10]
        _prev = _bug_seen.get(b['id'])
        if _prev is not None:
            # 已经是我的待办：就地升级成「挂起到期」，不新增一条
            _prev.update({
                'title': _title,
                'action': '挂起到期',
                'todo': '挂起到期，决定继续延期还是关掉',
                'due': _due,
                'days_left': 0,
                'level': 'overdue',
            })
            continue
        out.append({
            'id': b['id'],
            'title': _title,
            'project': '部门测试 · %s' % (b.get('campaign_name') or '缺陷'),
            'code': b.get('bug_no') or '',
            'action': '挂起到期',
            'status': '挂起',
            'todo': '挂起到期，决定继续延期还是关掉',
            'due': _due,
            'days_left': 0,
            'level': 'overdue',
            'url': '/dept_testing/defects/%d' % b['id'],
        })
    order = {'overdue': 0, 'soon': 1, 'near': 2, 'later': 3, 'none': 4}
    out.sort(key=lambda x: order.get(x.get('level'), 9))
    return out

# v17.8.9.0 精简版页面（必须放在文件末尾，避免与旧路由循环导入）
from . import qt_lean  # noqa: E402,F401


# ------------------------------------------------------------------ 全平台待审批总览契约
@blueprint.route('/approvals')
def approvals():
    """平台待审批总览的落地页：把转测双确认和用例会签汇总成可直接点开的清单。
    总览卡片只给数量；没有这个页面，管理员点进来只会看到 35 个测试任务的普通列表，
    仍要自己逐个找，14 项待审批等于没有入口。"""
    if not D.is_admin():
        flash('无权限查看审批清单', 'error')
        return redirect(url_for('dept_testing.tasks'))
    D.ensure()
    transfers = D.q(
        'SELECT t.confirm_status, t.product_manager, t.test_manager, '
        '       r.version_no, r.id AS round_id, '
        '       c.id AS campaign_id, c.name AS campaign_name, c.product_code '
        'FROM %s t JOIN %s r ON r.id=t.round_id JOIN %s c ON c.id=r.campaign_id '
        'WHERE r.status IN (?,?) AND c.status="active" AND t.confirm_status IN (?,?) '
        'ORDER BY r.id' % (D.t('qt_transfers'), D.t('qt_rounds'), D.t('qt_campaigns')),
        ('待研发确认', '待测试接收', '待研发确认', '待测试接收'))
    cases = D.q(
        'SELECT cr.case_id, cs.code, cs.title, cs.campaign_id, cs.review_status, '
        '       c.name AS campaign_name, c.product_code, cr.reviewer '
        'FROM %s cr JOIN %s cs ON cs.id=cr.case_id '
        'LEFT JOIN %s c ON c.id=cs.campaign_id '
        'WHERE cr.decision=? AND cs.deleted_at IS NULL AND cs.review_status="reviewing" '
        'ORDER BY cr.id LIMIT 200' % (D.t('qt_case_reviewers'), D.t('qt_cases'), D.t('qt_campaigns')),
        ('pending',))
    return render_template('qt_lean_approvals.html', **_ctx(page='approvals',
                           transfers=transfers, cases=cases,
                           total=len(transfers) + len(cases)))


def admin_approval_summary(db, username):
    """平台管理员看到的部门测试待审批：转测双确认 + 用例会签。"""
    transfer_n = case_n = 0
    try:
        D.ensure()
        transfer_n = D.q(
            'SELECT COUNT(*) c FROM %s t JOIN %s r ON r.id=t.round_id JOIN %s c ON c.id=r.campaign_id '
            'WHERE r.status IN (?,?) AND c.status="active" AND t.confirm_status IN (?,?)'
            % (D.t('qt_transfers'), D.t('qt_rounds'), D.t('qt_campaigns')),
            ('待研发确认', '待测试接收', '待研发确认', '待测试接收'))[0]['c']
        case_n = D.q(
            "SELECT COUNT(*) c FROM %s cr JOIN %s cs ON cs.id=cr.case_id "
            "WHERE cr.decision='pending' AND cs.deleted_at IS NULL" % (
                D.t('qt_case_reviewers'), D.t('qt_cases')))[0]['c']
    except Exception:
        pass
    total = int(transfer_n or 0) + int(case_n or 0)
    return [{
        'key': 'dept_testing_pending',
        'name': '部门测试审批',
        'count': total,
        'url': '/dept_testing/approvals',
        'icon': '🧪',
        'note': '转测确认 %d · 用例会签 %d' % (int(transfer_n or 0), int(case_n or 0)),
    }]


def workflow_action(ctx):
    """内置审批引擎回调：转测研发会签通过后推进业务状态。"""
    return qt_lean.transfer_workflow_action(ctx)
