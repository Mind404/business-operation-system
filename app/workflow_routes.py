# -*- coding: utf-8 -*-
"""流程中心路由：我的审批、实例详情、模板管理、发起流程与 JSON API。"""
import csv
import io
import json
import os
import sqlite3
from datetime import datetime

from flask import (Blueprint, Response, current_app, flash, jsonify, redirect,
                   render_template, request, session, url_for)

from plugin_system import get_db, get_plugin_db
import workflow_engine as wf

workflow_bp = Blueprint('workflow', __name__, url_prefix='/workflow')

# v17.11.2.0：文案收敛到 app/enums.py（审批实例状态与缺陷/需求同一注册表）
try:
    from enums import WORKFLOW_STATUS_CN as _WF_STATUS_CN
except ImportError:
    from app.enums import WORKFLOW_STATUS_CN as _WF_STATUS_CN


def _workflow_return_url(inst, fallback=None):
    """转测会签回到转测单子页，让审批人处理完还能看到审批对象；其他流程回审批详情。

    v17.11.5.0：与「待办/通知/我的审批」共用同一个入口函数，避免一边让人进业务页、
    另一边把人扔到独立审批页。
    """
    try:
        return wf.business_entry_url(inst)
    except Exception:
        return fallback or url_for('workflow.instance', instance_id=inst['id'])


def _current_user():
    return {
        'id': session.get('user_id'),
        'name': session.get('user_name', ''),
        'role': session.get('user_role', ''),
        'username': session.get('username', ''),
    }


def _user_labels(db):
    try:
        rows = db.execute("SELECT username, display_name FROM users WHERE COALESCE(deleted,0)=0").fetchall()
    except Exception:
        rows = []
    return {str(r['username']): (r['display_name'] or r['username']) for r in rows}


def _decorate_catalog(db, catalog):
    """给每条规则补上“人能看懂”的审批链，规则中心不再只显示流程名。"""
    users = _user_labels(db)
    role_labels = {'admin': '平台管理员', 'platform_admin': '平台管理员', 'user': '普通用户'}
    for group in catalog:
        for ev in group.get('events') or []:
            for rule in ev.get('rules') or []:
                steps = []
                try:
                    row, ver = wf.get_current_version(db, rule['def_key'])
                    definition = json.loads(ver['graph_json']) if ver else {}
                    parsed = wf.parse_simple_definition(definition) or {}
                    for st in parsed.get('steps') or []:
                        typ = st.get('assignee_type') or ''
                        val = str(st.get('assignee_value') or '')
                        if typ == 'user':
                            approver = users.get(val, val)
                        elif typ == 'role':
                            approver = role_labels.get(val, val)
                        elif typ == 'record_field':
                            field_label = next((f.get('label') for f in (ev.get('context_fields') or [])
                                                if f.get('key') == val), val)
                            approver = field_label or '业务负责人'
                        elif typ == 'initiator':
                            approver = '发起人'
                        else:
                            approver = val or '待定'
                        backup = ''
                        if st.get('backup_assignee_type') == 'user' and st.get('backup_assignee_value'):
                            bv = str(st['backup_assignee_value'])
                            backup = users.get(bv, bv)
                        steps.append({'name': st.get('name') or '审批',
                                      'approver': approver,
                                      'backup': backup})
                except Exception:
                    steps = []
                rule['chain'] = steps
            # 节点级预览：如果是“全部”规则，取第一条可展示的链
            ev['preview_chain'] = (ev.get('rules') or [{}])[0].get('chain') if ev.get('rules') else []
    return catalog


def _render_admin_center(default_tab='rules'):
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    tab = (request.args.get('tab') or default_tab or 'rules').strip()
    if tab not in ('rules', 'runtime', 'advanced'):
        tab = 'rules'
    catalog = _decorate_catalog(db, wf.event_catalog(db))
    for g in catalog:
        cfg = gate_unc = 0
        for e in g.get('events') or []:
            if e.get('rules'):
                cfg += 1
            elif e.get('node_kind') == 'gate':
                gate_unc += 1
        g['cfg_count'] = cfg
        g['gate_unc'] = gate_unc
    total_events = sum(len(g['events']) for g in catalog)
    configured_events = sum(1 for g in catalog for e in g['events'] if e.get('rules'))
    direct_count = db.execute(
        "SELECT COUNT(*) c FROM wf_event_log WHERE matched=0 AND mode IN ('unmatched','skipped')").fetchone()['c']
    direct_rows = db.execute(
        "SELECT * FROM wf_event_log WHERE matched=0 AND mode IN ('unmatched','skipped') "
        "ORDER BY id DESC LIMIT 30").fetchall()
    blocked_count = db.execute(
        "SELECT COUNT(*) c FROM wf_event_log WHERE mode='blocked'").fetchone()['c']
    blocked_rows = db.execute(
        "SELECT * FROM wf_event_log WHERE mode='blocked' ORDER BY id DESC LIMIT 30").fetchall()
    defs = wf.list_definitions(db)
    instances = wf.list_instances(db, limit=80)
    st = wf.stats(db)
    outbox = wf.outbox_rows(db)
    subscriptions = wf.list_subscriptions(db)
    plugin_rows = []
    try:
        from plugin_system import _manifest_map
        for pid, man in (_manifest_map() or {}).items():
            events = ((man or {}).get('workflow') or {}).get('events') or []
            if not events:
                continue
            plugin_rows.append({
                'id': pid,
                'name': (man or {}).get('name') or pid,
                'token': wf.plugin_event_token(pid),
                'event_count': len(events),
                'source': (man or {}).get('source') or 'builtin',
            })
    except Exception:
        plugin_rows = []
    return render_template('workflow_rules.html',
                           catalog=catalog, total_events=total_events,
                           configured_events=configured_events,
                           unconfigured_events=total_events - configured_events,
                           direct_count=direct_count, direct_rows=direct_rows,
                           blocked_count=blocked_count, blocked_rows=blocked_rows,
                           scopes=wf.SCOPE_TYPES, modes=wf.EVENT_MODES,
                           definitions=defs, instances=instances, stats=st,
                           outbox=outbox, subscriptions=subscriptions,
                           timeout_hours=wf.timeout_hours(db),
                           retention_days=wf.retention_days(db),
                           plugin_rows=plugin_rows, tab=tab,
                           scope_options=_scope_options(), user=_current_user())


def _login_required():
    if not session.get('user_id'):
        return redirect(url_for('login', next=request.path))
    return None


def _admin_required():
    if session.get('user_role') not in ('platform_admin','admin'):
        flash('仅平台管理员可以管理流程模板', 'error')
        return redirect(url_for('index'))
    return None


def _db():
    return get_db()


def _simple_payload_from_form(def_key, name, category, description):
    names = request.form.getlist('step_name')
    types = request.form.getlist('step_assignee_type')
    values = request.form.getlist('step_assignee_value')
    modes = request.form.getlist('step_mode')
    counts = request.form.getlist('step_required_count')
    req_comments = request.form.getlist('step_require_comment')
    req_attachments = request.form.getlist('step_require_attachment')
    checklists = request.form.getlist('step_checklist')
    steps = []
    for i, raw_name in enumerate(names):
        step_type = types[i] if i < len(types) else ''
        if not (raw_name.strip() or step_type):
            continue
        steps.append({
            'name': raw_name.strip(),
            'assignee_type': step_type,
            'assignee_value': values[i].strip() if i < len(values) else '',
            'mode': modes[i] if i < len(modes) and modes[i] else 'any',
            'required_count': int(counts[i]) if i < len(counts) and str(counts[i]).strip().isdigit() else 0,
            'requirements': {
                'comment': i < len(req_comments) and req_comments[i] == '1',
                'attachment': i < len(req_attachments) and req_attachments[i] == '1',
                'checklist': [x.strip() for x in (checklists[i] if i < len(checklists) else '').splitlines() if x.strip()],
            },
        })
    action_key = (request.form.get('action_key') or '').strip()
    action = None
    if action_key:
        meta = next((a for a in wf.action_options() if a['key'] == action_key), None)
        if not meta:
            raise ValueError('所选动作不存在，请刷新后重试')
        action = {'key': action_key, 'label': meta['label'], 'plugin': meta['plugin']}
    return wf.build_simple_definition(def_key, name, steps, action, category, description)


def _instance_visible(inst, user):
    if not inst:
        return False
    if user['role'] in ('platform_admin','admin'):
        return True
    if int(inst['initiator_id'] or 0) == int(user['id'] or 0):
        return True
    tasks = wf.get_tasks(_db(), inst['id'])
    return any((t['assignee_id'] and int(t['assignee_id']) == int(user['id']))
               or (t['candidate_role'] and t['candidate_role'] == user['role']) for t in tasks)


@workflow_bp.app_context_processor
def _inject_workflow_nav():
    try:
        if not session.get('user_id'):
            return {'workflow_pending_count': 0}
        # v17.9.49.0：全局导航每个页面都渲染，这里改为复用请求级主库连接，不再每页新开一次
        try:
            import plugin_system
            db = plugin_system._main_db()
        except Exception:
            db = sqlite3.connect(current_app.config['DATABASE'], timeout=3.0)
        c = db.execute(
            "SELECT COUNT(*) c FROM wf_tasks t JOIN wf_instances i ON i.id=t.instance_id "
            "WHERE t.status='pending' AND i.status IN ('running','waiting') "
            "AND ((t.assignee_id IS NOT NULL AND t.assignee_id=?) OR (t.candidate_role<>'' AND t.candidate_role=?))",
            (session.get('user_id'), session.get('user_role', ''))).fetchone()['c']
        return {'workflow_pending_count': c}
    except Exception:
        return {'workflow_pending_count': 0}


@workflow_bp.before_request
def _workflow_before():
    # v13.8：外部插件事件接口走令牌校验，不要求登录会话
    # v14：门禁接口同样走插件令牌，供外部插件在服务端调用
    path = request.path.rstrip('/')
    # v16.0.2.0：先建表并从库装载事件清单，再做鉴权分支。
    # 否则进程重启后第一个请求若来自插件上报接口，事件清单还没装回内存，
    # 会被误判为「事件未注册」。
    try:
        db = _db()
        wf.init_tables(db)
        wf.seed_defaults(db)
    except Exception as e:
        current_app.logger.warning('workflow init failed: %s', e)
    if path == '/workflow/api/plugin-events' or path.startswith('/workflow/api/gate/'):
        return None
    auth = _login_required()
    if auth:
        return auth
    try:
        # 每次进入流程页面顺手推进待投递事件；失败不影响页面
        wf.dispatch_outbox(_db(), limit=10)
    except Exception:
        pass
    return None


@workflow_bp.route('/')
def my_tasks():
    # v13.2：流程待办已并入我的工作台；保留入口做兼容跳转。
    return redirect(url_for('index'))


@workflow_bp.route('/instance/<instance_id>')
def instance(instance_id):
    user = _current_user()
    db = _db()
    inst = wf.get_instance(db, instance_id)
    if not inst or not _instance_visible(inst, user):
        flash('流程不存在或无权查看', 'error')
        return redirect(url_for('index'))
    definition_row = db.execute(
        'SELECT * FROM wf_definition_versions WHERE def_key=? AND version=?',
        (inst['def_key'], inst['def_version'])).fetchone()
    definition = json.loads(definition_row['graph_json']) if definition_row else {}
    tasks = wf.get_tasks(db, instance_id)
    events = wf.get_events(db, instance_id)
    my_pending = [t for t in tasks if t['status'] == 'pending'
                  and ((t['assignee_id'] and int(t['assignee_id']) == int(user['id']))
                       or (t['candidate_role'] and t['candidate_role'] == user['role']))]
    # v13.9：审批进度时间线，显示每步谁处理、耗时、当前卡在谁
    now = datetime.now()
    node_pos = {}
    for i, n in enumerate((definition or {}).get('nodes') or []):
        if n.get('id'):
            node_pos[n['id']] = i
    # 同一节点上：前加签人先发生，后加签在原审批人之后发生
    pre_parents = {t['parent_task_id'] for t in tasks
                   if t['is_sign'] and (t['sign_position'] or '') == 'pre' and t['parent_task_id']}

    def _timeline_key(t):
        if t['is_sign']:
            sign_rank = -1 if (t['sign_position'] or '') == 'pre' else 1
        else:
            sign_rank = 1 if t['id'] in pre_parents else 0
        return (node_pos.get(t['node_id'], 9999), sign_rank, t['created_at'] or '', t['id'])
    timeline = []
    for idx, t in enumerate(sorted(tasks, key=_timeline_key), 1):
        try:
            started = datetime.strptime(t['created_at'], '%Y-%m-%d %H:%M:%S')
        except Exception:
            started = None
        end_at = t['completed_at'] or ''
        if end_at:
            try:
                ended = datetime.strptime(end_at, '%Y-%m-%d %H:%M:%S')
            except Exception:
                ended = None
        else:
            ended = now if t['status'] in ('pending', 'pending_sign') else None
        hours = round((ended - started).total_seconds() / 3600, 1) if (started and ended) else None
        timeline.append({
            'no': idx, 'name': t['name'] or t['node_id'], 'assignee': t['assignee_name'] or '',
            'status': t['status'], 'decision': t['decision'] or '', 'comment': t['comment'] or '',
            'created_at': t['created_at'] or '', 'completed_at': t['completed_at'] or '',
            'hours': hours, 'is_sign': bool(t['is_sign']),
            'sign_position': t['sign_position'] or '',
        })
    context = {}
    try:
        context = json.loads(inst['context_json'] or '{}')
    except Exception:
        pass
    pending_req = {'comment': 0, 'attachment': 0, 'checklist': []}
    if my_pending:
        t0 = my_pending[0]
        try:
            pending_req['checklist'] = json.loads(t0['checklist_json'] or '[]')
        except Exception:
            pending_req['checklist'] = []
        pending_req['comment'] = int(t0['require_comment'] or 0)
        pending_req['attachment'] = int(t0['require_attachment'] or 0)
    return render_template('workflow_instance.html', inst=inst, definition=definition,
                           tasks=tasks, events=events, my_pending=my_pending,
                           timeline=timeline, pending_req=pending_req,
                           context=context, user=user, is_admin=user['role'] in ('platform_admin','admin'))


@workflow_bp.route('/task/<int:task_id>/action', methods=['POST'])
def task_action(task_id):
    user = _current_user()
    db = _db()
    decision = (request.form.get('decision') or '').strip()
    comment = (request.form.get('comment') or '').strip()
    # v17.11.5.0：驳回必须写意见，服务端兜底（前端 lockWfApproval 只管一个页面，
    # 独立审批页和直接提交都绕得过去，所以口径要落在审批入口上）。
    if decision == 'reject' and not comment:
        t = db.execute('SELECT t.require_comment, i.record_type FROM wf_tasks t '
                       'LEFT JOIN wf_instances i ON i.id=t.instance_id WHERE t.id=?', (task_id,)).fetchone()
        if t is not None and (int(t['require_comment'] or 0) or (t['record_type'] or '') == 'qt_transfer'):
            flash('驳回必须填写审批意见，写明需要补充或修改的内容', 'error')
            inst_row = db.execute('SELECT * FROM wf_instances WHERE id=?',
                                  (db.execute('SELECT instance_id FROM wf_tasks WHERE id=?', (task_id,)).fetchone()['instance_id'],)).fetchone()
            return redirect(_workflow_return_url(inst_row) if inst_row else url_for('index'))
    attachment = ''
    try:
        f = request.files.get('attachment')
        if f and f.filename:
            from werkzeug.utils import secure_filename
            import time as _t
            safe = secure_filename(f.filename) or 'attachment'
            stored = '%s_%s_%s' % (_t.strftime('%Y%m%d%H%M%S'), task_id, safe)
            folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'wf_attachments')
            os.makedirs(folder, exist_ok=True)
            f.save(os.path.join(folder, stored))
            attachment = stored
        inst = wf.approve_task(db, task_id, user['id'], user['name'], user['role'], decision, comment,
                               attachment=attachment, checklist=request.form.get('checklist') or '')
        flash('审批已提交：%s' % _WF_STATUS_CN.get(inst['status'], inst['status']), 'success')
        return redirect(_workflow_return_url(inst))
    except Exception as e:
        flash('审批失败：%s' % e, 'error')
        task = db.execute('SELECT * FROM wf_tasks WHERE id=?', (task_id,)).fetchone()
        if task:
            inst = db.execute('SELECT * FROM wf_instances WHERE id=?', (task['instance_id'],)).fetchone()
            if inst:
                return redirect(_workflow_return_url(inst))
            return redirect(url_for('workflow.instance', instance_id=task['instance_id']))
        return redirect(url_for('index'))


@workflow_bp.route('/attachment/<path:filename>')
def attachment_download(filename):
    from flask import send_from_directory, abort
    user = _current_user()
    if not user:
        return redirect(url_for('login'))
    db = _db()
    task = db.execute('SELECT * FROM wf_tasks WHERE attachment_path=?', (filename,)).fetchone()
    if not task:
        abort(404)
    inst = db.execute('SELECT * FROM wf_instances WHERE id=?', (task['instance_id'],)).fetchone()
    if not inst:
        abort(404)
    allowed = (user['role'] in ('platform_admin','admin')
               or int(inst['initiator_id'] or 0) == int(user['id'] or 0)
               or int(task['assignee_id'] or 0) == int(user['id'] or 0))
    if not allowed:
        abort(403)
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'wf_attachments')
    return send_from_directory(folder, filename, as_attachment=True)


@workflow_bp.route('/task/<int:task_id>/transfer', methods=['POST'])
def task_transfer(task_id):
    user = _current_user()
    db = _db()
    try:
        wf.transfer_task(db, task_id, (request.form.get('target_user') or '').strip(),
                         user['id'], user['name'], user['role'])
        flash('已转办。', 'success')
    except Exception as e:
        flash('转办失败：%s' % e, 'error')
    task = db.execute('SELECT instance_id FROM wf_tasks WHERE id=?', (task_id,)).fetchone()
    return redirect(url_for('workflow.instance', instance_id=task['instance_id']) if task else url_for('workflow.my_tasks'))


@workflow_bp.route('/instance/<instance_id>/urge', methods=['POST'])
def instance_urge(instance_id):
    user = _current_user()
    try:
        n = wf.urge_instance(_db(), instance_id, user['id'], user['name'])
        flash('已催办 %d 人。' % n, 'success')
    except Exception as e:
        flash('催办失败：%s' % e, 'error')
    return redirect(url_for('workflow.instance', instance_id=instance_id))


@workflow_bp.route('/task/<int:task_id>/sign', methods=['POST'])
def task_sign(task_id):
    user = _current_user()
    db = _db()
    try:
        wf.add_sign(
            db, task_id, user['id'], user['name'], user['role'],
            target_user=(request.form.get('target_user') or '').strip(),
            position=(request.form.get('position') or 'post').strip(),
            note=(request.form.get('note') or '').strip())
        flash('加签已提交，被加签人已收到待办。', 'success')
    except Exception as e:
        flash('加签失败：%s' % e, 'error')
    task = db.execute('SELECT * FROM wf_tasks WHERE id=?', (task_id,)).fetchone()
    return redirect(url_for('workflow.instance', instance_id=task['instance_id']) if task else url_for('index'))


@workflow_bp.route('/instance/<instance_id>/withdraw', methods=['POST'])
def instance_withdraw(instance_id):
    user = _current_user()
    db = _db()
    try:
        inst = wf.withdraw_instance(db, instance_id, user['id'], user['name'], user['role'],
                                    (request.form.get('reason') or '').strip())
        flash('审批已撤回，业务单据已退回可编辑状态。', 'warning')
        return redirect(url_for('workflow.instance', instance_id=inst['id']))
    except Exception as e:
        flash('撤回失败：%s' % e, 'error')
        return redirect(url_for('workflow.instance', instance_id=instance_id))


@workflow_bp.route('/instance/<instance_id>/export')
def instance_export(instance_id):
    user = _current_user()
    db = _db()
    inst = wf.get_instance(db, instance_id)
    if not inst or not _instance_visible(inst, user):
        flash('流程不存在或无权查看', 'error')
        return redirect(url_for('index'))
    tasks = wf.get_tasks(db, instance_id)
    events = wf.get_events(db, instance_id)
    try:
        context = json.loads(inst['context_json'] or '{}')
    except Exception:
        context = {}
    fmt = (request.args.get('format') or 'csv').lower()
    payload = {
        'instance': dict(inst),
        'context': context,
        'tasks': [dict(t) for t in tasks],
        'events': [dict(e) for e in events],
        'exported_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'exported_by': user['name'],
    }
    if fmt == 'json':
        body = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        return Response(body, mimetype='application/json; charset=utf-8',
                        headers={'Content-Disposition': 'attachment; filename="approval-%s.json"' % instance_id})
    if fmt == 'md':
        lines = ['# 审批记录：%s' % (inst['title'] or instance_id), '',
                 '- 实例：`%s`' % instance_id, '- 模板：`%s` v%s' % (inst['def_key'], inst['def_version']),
                 '- 业务单号：`%s`' % (inst['business_key'] or '—'),
                 '- 状态：%s' % inst['status'],
                 '- 发起人：%s' % (inst['initiator_name'] or '—'),
                 '- 发起时间：%s' % (inst['created_at'] or '—'),
                 '- 结束时间：%s' % (inst['ended_at'] or '—'), '', '## 审批任务', '',
                 '| 步骤 | 节点 | 审批人 | 状态 | 意见 | 创建 | 完成 |',
                 '|---|---|---|---|---|---|---|']
        for i, t in enumerate(tasks, 1):
            lines.append('| %d | %s | %s | %s | %s | %s | %s |' % (
                i, (t['name'] or '').replace('|', '／'), (t['assignee_name'] or '').replace('|', '／'),
                t['status'], (t['comment'] or '').replace('|', '／').replace('\n', ' '),
                t['created_at'] or '', t['completed_at'] or ''))
        lines += ['', '## 审批轨迹', '', '| 时间 | 事件 | 操作人 | 详情 |', '|---|---|---|---|']
        for e in events:
            lines.append('| %s | %s | %s | %s |' % (
                e['created_at'] or '', e['event_type'], (e['actor_name'] or '').replace('|', '／'),
                (e['detail_json'] or '').replace('|', '／').replace('\n', ' ')[:500]))
        body = '\n'.join(lines)
        return Response(body, mimetype='text/markdown; charset=utf-8',
                        headers={'Content-Disposition': 'attachment; filename="approval-%s.md"' % instance_id})
    buf = io.StringIO()
    writer = csv.writer(buf)

    def _safe_csv(v):
        # 防止审批意见/业务字段以 = + - @ 开头时被 Excel 当公式执行
        if isinstance(v, str) and v[:1] in ('=', '+', '-', '@', '\t', '\r'):
            return "'" + v
        return v

    def _row(values):
        writer.writerow([_safe_csv(v) for v in values])
    _row(['流程实例导出'])
    _row(['实例编号', instance_id, '标题', inst['title'] or '', '状态', inst['status']])
    _row(['业务对象', '%s/%s' % (inst['record_type'] or '', inst['record_id'] or ''),
          '业务键', inst['business_key'] or '', '模板', inst['def_key']])
    _row(['发起人', inst['initiator_name'] or '', '发起时间', inst['created_at'] or '',
          '结束时间', inst['ended_at'] or ''])
    _row([])
    _row(['审批任务'])
    _row(['任务ID', '节点', '任务名', '审批人', '状态', '决定', '意见', '加签位置', '创建时间', '完成时间'])
    for t in tasks:
        _row([t['id'], t['node_id'], t['name'] or '', t['assignee_name'] or '',
              t['status'], t['decision'] or '', t['comment'] or '',
              t['sign_position'] or '', t['created_at'] or '', t['completed_at'] or ''])
    _row([])
    _row(['审批轨迹'])
    _row(['时间', '事件', '操作人', '详情'])
    for e in events:
        _row([e['created_at'] or '', e['event_type'], e['actor_name'] or '',
              e['detail_json'] or ''])
    _row([])
    _row(['业务上下文', json.dumps(context, ensure_ascii=False, default=str)])
    body = '\ufeff' + buf.getvalue()
    return Response(body, mimetype='text/csv; charset=utf-8',
                    headers={'Content-Disposition': 'attachment; filename="approval-%s.csv"' % instance_id})


@workflow_bp.route('/start', methods=['GET', 'POST'])
def start():
    user = _current_user()
    db = _db()
    defs = wf.list_definitions(db)
    def_key = (request.values.get('def_key') or 'generic_approval').strip()
    error = None
    if request.method == 'POST':
        try:
            context_raw = (request.form.get('context_json') or '{}').strip()
            context = json.loads(context_raw) if context_raw else {}
            if not isinstance(context, dict):
                raise ValueError('上下文必须是 JSON 对象')
            inst = wf.start_instance(
                db, def_key,
                plugin_id=(request.form.get('plugin_id') or 'platform').strip(),
                record_type=(request.form.get('record_type') or '').strip(),
                record_id=(request.form.get('record_id') or '').strip(),
                business_key=(request.form.get('business_key') or '').strip(),
                title=(request.form.get('title') or '').strip(),
                context=context,
                event_key=(request.form.get('event_key') or '').strip(),
                initiator_id=user['id'], initiator_name=user['name'])
            flash('流程已发起', 'success')
            return redirect(url_for('workflow.instance', instance_id=inst['id']))
        except Exception as e:
            error = str(e)
    return render_template('workflow_start.html', definitions=defs, def_key=def_key, error=error)


@workflow_bp.route('/start/wbs/task/<int:tid>', methods=['POST'])
def start_wbs_task(tid):
    user = _current_user()
    db = _db()
    t = db.execute('SELECT * FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
    if not t:
        flash('WBS 任务不存在', 'error')
        return redirect(url_for('wbs.wbs_projects'))
    p = db.execute('SELECT * FROM wbs_projects WHERE id=?', (t['project_id'],)).fetchone()
    try:
        open_inst = db.execute(
            "SELECT id FROM wf_instances WHERE business_key=? AND status IN ('running','waiting','error') "
            "ORDER BY created_at DESC LIMIT 1", ('WBS-TASK-%s' % tid,)).fetchone()
        if open_inst:
            flash('该任务已有进行中的平台审批流', 'success')
            return redirect(url_for('workflow.instance', instance_id=open_inst['id']))
        old_status = t['approval_status']
        db.execute("UPDATE wbs_tasks SET approval_status='待审批' WHERE id=?", (tid,))
        db.commit()
        inst = wf.start_instance(
            db, 'wbs_task_approval', plugin_id='wbs', record_type='task', record_id=str(tid),
            business_key='WBS-TASK-%s' % tid, title='%s / %s' % ((p['name'] if p else ''), t['name'] or ('任务 #%s' % tid)),
            context={'owner': t['owner'] or '', 'participants': t['participants'] or '',
                     'project_id': t['project_id'], 'wbs_code': t['wbs_code'] or '',
                     'task_name': t['name'] or '', 'current_status': t['approval_status'] or ''},
            initiator_id=user['id'], initiator_name=user['name'])
        flash('已发起平台审批流', 'success')
        return redirect(url_for('workflow.instance', instance_id=inst['id']))
    except Exception as e:
        try:
            db.execute("UPDATE wbs_tasks SET approval_status=? WHERE id=?", (old_status, tid))
            db.commit()
        except Exception:
            pass
        flash('发起失败：%s' % e, 'error')
        return redirect(url_for('wbs.wbs_project_detail', pid=t['project_id']))


# ============================================================
# 管理员
# ============================================================

@workflow_bp.route('/admin')
def admin_home():
    # v13.8：并入“审批中心”，旧地址保留并默认打开运行记录页签
    return _render_admin_center('runtime')


@workflow_bp.route('/admin/definition/<def_key>', methods=['GET', 'POST'])
def admin_definition(def_key):
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    row, ver = wf.get_current_version(db, def_key)
    if not row:
        flash('流程模板不存在', 'error')
        return redirect(url_for('workflow.admin_home'))
    error = None
    definition = json.loads(ver['graph_json']) if ver else {}
    if request.method == 'POST':
        try:
            name = (request.form.get('name') or row['name']).strip()
            category = (request.form.get('category') or row['category']).strip()
            description = (request.form.get('description') or row['description']).strip()
            if request.form.get('editor_mode') == 'simple':
                payload = _simple_payload_from_form(def_key, name, category, description)
            else:
                payload = json.loads(request.form.get('definition_json') or '{}')
            wf.save_definition(db, def_key, name, payload, actor=_current_user()['name'],
                               category=category, description=description)
            _apply_trigger_from_form(db, def_key)
            flash('新版本已发布；运行中的实例仍使用旧版本', 'success')
            return redirect(url_for('workflow.admin_definition', def_key=def_key))
        except Exception as e:
            error = str(e)
            definition = json.loads(json.dumps(payload)) if 'payload' in locals() else definition
    return render_template('workflow_definition.html', def_row=row, ver=ver,
                           definition_json=json.dumps(definition, ensure_ascii=False, indent=2),
                           simple=wf.parse_simple_definition(definition),
                           actions=wf.action_options(),
                           events=wf.event_options(), event_groups=wf.event_catalog(db), modes=wf.EVENT_MODES,
                           trigger=wf.get_trigger_for_def(db, def_key),
                           versions=wf.list_versions(db, def_key), error=error)


@workflow_bp.route('/admin/definition/new', methods=['GET', 'POST'])
def admin_definition_new():
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    error = None
    prefill = {}
    starter = {
        'key': 'new_process', 'name': '新流程',
        'nodes': [
            {'id': 'start', 'type': 'start', 'name': '开始', 'next': 'approve'},
            {'id': 'approve', 'type': 'approval', 'name': '负责人审批',
             'assignee': {'type': 'role', 'value': 'admin'}, 'mode': 'any',
             'next': {'approve': 'end_approve', 'reject': 'end_reject', 'return': 'end_return'}},
            {'id': 'end_approve', 'type': 'end', 'name': '已通过'},
            {'id': 'end_reject', 'type': 'end', 'name': '已驳回'},
            {'id': 'end_return', 'type': 'end', 'name': '已退回'},
        ],
    }
    # 从状态变更节点进入时，自动带出推荐流程（审批人可再调整）
    event_key = (request.args.get('event') or '').strip()
    if request.method == 'GET' and event_key:
        ev = wf.get_event(event_key)
        if ev:
            bound = db.execute('SELECT def_key FROM wf_triggers WHERE plugin_id=? AND event_key=?',
                               (ev['plugin'], event_key)).fetchone()
            if bound and wf.get_current_version(db, bound['def_key'])[0]:
                flash('该状态变更节点已绑定流程「%s」，可直接修改' % bound['def_key'], 'info')
                return redirect(url_for('workflow.admin_definition', def_key=bound['def_key']))
            try:
                starter = wf.build_default_definition_for_event(ev['plugin'], event_key, db=db)
                prefill = {'def_key': starter['key'], 'name': starter['name'],
                           'category': '业务流程',
                           'description': ev.get('description') or ev.get('label')}
            except Exception as e:
                error = '自动生成失败：%s' % e
    if request.method == 'POST':
        try:
            name = (request.form.get('name') or '').strip()
            def_key = (request.form.get('def_key') or '').strip()
            auto_key = request.form.get('auto_key') == '1'
            if auto_key or not def_key:
                def_key = wf.generate_def_key(db, name=name,
                                              event_key=(request.form.get('trigger_event') or '').split(':')[-1])
            category = (request.form.get('category') or '通用').strip()
            description = (request.form.get('description') or '').strip()
            if request.form.get('editor_mode') == 'simple':
                payload = _simple_payload_from_form(def_key, name, category, description)
            else:
                payload = json.loads(request.form.get('definition_json') or '{}')
                payload['key'] = def_key
                payload['name'] = name
            wf.save_definition(db, def_key, name, payload, actor=_current_user()['name'],
                               category=category, description=description)
            _apply_trigger_from_form(db, def_key)
            flash('流程模板已创建', 'success')
            return redirect(url_for('workflow.admin_definition', def_key=def_key))
        except Exception as e:
            error = str(e)
            starter = payload if 'payload' in locals() else starter
    return render_template('workflow_definition.html', def_row=None, ver=None,
                           prefill=prefill,
                           definition_json=json.dumps(starter, ensure_ascii=False, indent=2),
                           simple=wf.parse_simple_definition(starter),
                           actions=wf.action_options(),
                           events=wf.event_options(), event_groups=wf.event_catalog(db), modes=wf.EVENT_MODES,
                           event_key_param=event_key,
                           trigger=wf.get_trigger_for_def(db, (prefill or {}).get('def_key') or ''),
                           versions=[], error=error, is_new=True)


@workflow_bp.route('/admin/instance/<instance_id>/retry', methods=['POST'])
def admin_retry(instance_id):
    deny = _admin_required()
    if deny:
        return deny
    try:
        wf.retry_instance(_db(), instance_id, _current_user()['id'], _current_user()['name'])
        flash('已重试流程', 'success')
    except Exception as e:
        flash('重试失败：%s' % e, 'error')
    return redirect(url_for('workflow.instance', instance_id=instance_id))


@workflow_bp.route('/admin/instance/<instance_id>/cancel', methods=['POST'])
def admin_cancel(instance_id):
    deny = _admin_required()
    if deny:
        return deny
    try:
        wf.cancel_instance(_db(), instance_id, _current_user()['id'], _current_user()['name'],
                           request.form.get('reason') or '管理员取消')
        flash('流程已取消', 'success')
    except Exception as e:
        flash('取消失败：%s' % e, 'error')
    return redirect(url_for('workflow.instance', instance_id=instance_id))


@workflow_bp.route('/admin/subscription', methods=['POST'])
def admin_subscription_add():
    deny = _admin_required()
    if deny:
        return deny
    try:
        wf.add_subscription(_db(), request.form.get('plugin_id'), request.form.get('event_type'),
                            request.form.get('action'))
        flash('事件订阅已保存', 'success')
    except Exception as e:
        flash('订阅保存失败：%s' % e, 'error')
    return redirect(url_for('workflow.admin_home'))


@workflow_bp.route('/admin/subscription/<int:sub_id>/delete', methods=['POST'])
def admin_subscription_delete(sub_id):
    deny = _admin_required()
    if deny:
        return deny
    try:
        wf.delete_subscription(_db(), sub_id)
        flash('订阅已删除', 'success')
    except Exception as e:
        flash('删除失败：%s' % e, 'error')
    return redirect(url_for('workflow.admin_home'))


@workflow_bp.route('/admin/audit.csv')
def admin_audit_csv():
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    rows = db.execute(
        'SELECT i.id, i.def_key, i.business_key, i.title, i.status, i.initiator_name, i.created_at, i.ended_at, '
        'e.seq, e.event_type, e.actor_name, e.detail_json, e.created_at AS event_at '
        'FROM wf_instances i LEFT JOIN wf_events e ON e.instance_id=i.id ORDER BY i.created_at DESC, e.seq'
    ).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['实例ID', '流程', '业务单号', '标题', '实例状态', '发起人', '发起时间', '结束时间',
                '事件序号', '事件', '操作人', '详情', '事件时间'])
    for r in rows:
        w.writerow([r['id'], r['def_key'], r['business_key'], r['title'], r['status'], r['initiator_name'],
                    r['created_at'], r['ended_at'], r['seq'], r['event_type'], r['actor_name'],
                    r['detail_json'], r['event_at']])
    data = ('\ufeff' + buf.getvalue()).encode('utf-8')
    return current_app.response_class(data, mimetype='text/csv',
                                      headers={'Content-Disposition': 'attachment; filename=workflow_audit.csv'})


# ============================================================
# JSON API（供插件或页面调用）
# ============================================================

@workflow_bp.route('/api/instances', methods=['POST'])
def api_start_instance():
    user = _current_user()
    if not user['id']:
        return jsonify({'ok': False, 'msg': '未登录'}), 401
    data = request.get_json(silent=True) or {}
    # v14.0.1.0：入参先校验，避免把 Python 内部异常文本透给前端
    if not (data.get('def_key') or '').strip():
        return jsonify({'ok': False, 'msg': '缺少流程定义 def_key'}), 400
    if not (data.get('title') or '').strip():
        return jsonify({'ok': False, 'msg': '缺少流程标题 title'}), 400
    try:
        inst = wf.start_instance(
            _db(), (data.get('def_key') or '').strip(),
            plugin_id=(data.get('plugin_id') or 'platform').strip(),
            record_type=(data.get('record_type') or '').strip(),
            record_id=str(data.get('record_id') or ''),
            business_key=(data.get('business_key') or '').strip(),
            title=(data.get('title') or '').strip(),
            context=data.get('context') or {},
            event_key=(data.get('event_key') or '').strip(),
            initiator_id=user['id'], initiator_name=user['name'])
        return jsonify({'ok': True, 'instance_id': inst['id'], 'status': inst['status']})
    except Exception as e:
        current_app.logger.warning('start_instance failed: %s', e, exc_info=True)
        msg = str(e) if isinstance(e, (RuntimeError, ValueError)) else '操作失败，请查看服务日志'
        return jsonify({'ok': False, 'msg': '流程发起失败：%s' % msg}), 400


@workflow_bp.route('/api/instances/<instance_id>')
def api_instance(instance_id):
    user = _current_user()
    db = _db()
    inst = wf.get_instance(db, instance_id)
    if not inst or not _instance_visible(inst, user):
        return jsonify({'ok': False, 'msg': 'not found'}), 404
    return jsonify({
        'ok': True,
        'instance': {
            'id': inst['id'], 'def_key': inst['def_key'], 'def_version': inst['def_version'],
            'status': inst['status'], 'current_node': inst['current_node'], 'decision': inst['decision'],
            'business_key': inst['business_key'], 'title': inst['title'],
            'initiator': inst['initiator_name'], 'created_at': inst['created_at'], 'ended_at': inst['ended_at'],
            'context': json.loads(inst['context_json'] or '{}'),
        },
        'tasks': [dict(r) for r in wf.get_tasks(db, instance_id)],
        'events': [dict(r) for r in wf.get_events(db, instance_id)],
    })


@workflow_bp.route('/api/tasks/mine')
def api_my_tasks():
    user = _current_user()
    if not user['id']:
        return jsonify({'ok': False, 'msg': '未登录'}), 401
    return jsonify({'ok': True, 'tasks': [dict(r) for r in wf.my_tasks(_db(), user['id'], user['role'])]})


# ============================================================
# v13.3 状态变更节点：目录 / 绑定 / 待发起队列
# ============================================================
def _apply_trigger_from_form(db, def_key):
    """保存流程时同步节点绑定：选了节点就绑定，选空则解绑。"""
    raw = (request.form.get('trigger_event') or '').strip()
    mode = (request.form.get('trigger_mode') or 'confirm').strip()
    actor = _current_user()['name']
    if not raw:
        wf.unbind_by_def(db, def_key)
        return
    if ':' not in raw:
        return
    plugin_id, event_key = raw.split(':', 1)
    # 容错：只写了对象段（project.approval）时补全插件前缀
    if not wf.get_event(event_key) and wf.get_event('%s.%s' % (plugin_id, event_key)):
        event_key = '%s.%s' % (plugin_id, event_key)
    # v13.7：已有规则改流程时保留原适用范围，避免误把“指定项目类型”扩成“全部”
    current = wf.get_trigger_for_def(db, def_key) or {}
    scope_type = (request.form.get('trigger_scope_type') or current.get('scope_type') or 'all').strip()
    scope_value = (request.form.get('trigger_scope_value') or current.get('scope_value') or '').strip()
    wf.bind_trigger(db, def_key, plugin_id, event_key, mode=mode, actor=actor,
                    scope_type=scope_type, scope_value=scope_value)


@workflow_bp.route('/admin/events/guide')
def admin_events_guide():
    """节点说明子页（v13.4）：给流程搭建者看的业务解释，不出现技术术语。"""
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    catalog = wf.event_catalog(db)
    bound_count = sum(1 for g in catalog for e in g['events'] if e.get('trigger'))
    return render_template('workflow_events_guide.html',
                           catalog=catalog,
                           modes=wf.EVENT_MODES,
                           stats=wf.stats(db),
                           bound_count=bound_count,
                           user=_current_user())


@workflow_bp.route('/api/plugin-events', methods=['POST'])
def plugin_events():
    """外部插件上报状态变更（服务间调用，不走登录会话）。

    请求头 X-Plugin-Token；请求体：
    {plugin_id, event_key, business_key, title, context, record_type, record_id}
    """
    data = request.get_json(silent=True) or {}
    plugin_id = str(data.get('plugin_id') or '').strip()
    event_key = str(data.get('event_key') or '').strip()
    token = request.headers.get('X-Plugin-Token') or data.get('token') or ''
    if not plugin_id or not event_key:
        return jsonify({'ok': False, 'msg': 'plugin_id 和 event_key 必填'}), 400
    if not wf.verify_plugin_event_token(plugin_id, token):
        return jsonify({'ok': False, 'msg': '插件令牌无效'}), 403
    ev = wf.get_event(event_key)
    if not ev or ev.get('plugin') != plugin_id:
        return jsonify({'ok': False, 'msg': '事件未注册或不属于该插件；请先在 manifest.workflow.events 声明'}), 400
    context = data.get('context') or {}
    if not isinstance(context, dict):
        return jsonify({'ok': False, 'msg': 'context 必须是对象'}), 400
    try:
        result = wf.emit_state_change(
            _db(), plugin_id, event_key,
            business_key=str(data.get('business_key') or ''),
            title=str(data.get('title') or ev.get('label') or event_key),
            context=context,
            record_type=str(data.get('record_type') or ev.get('record_type') or ''),
            record_id=str(data.get('record_id') or ''),
            initiator_name=str(data.get('initiator_name') or '外部插件'),
        )
    except Exception as e:
        return jsonify({'ok': False, 'msg': '事件处理失败：%s' % e}), 500
    return jsonify({'ok': True, **result})


@workflow_bp.route('/api/gate/check', methods=['POST'])
def gate_check_api():
    """插件检查审批门禁（服务间调用，不走登录会话）。

    请求头 X-Plugin-Token；请求体：
    {plugin_id, action_key, event_key, record_type, record_id, business_key, ttl_minutes}
    返回 allowed / code / reason / token / expires_at。
    通过则发一张一次性放行条；插件执行完受控动作后必须调用 /api/gate/consume 回写结果。
    """
    data = request.get_json(silent=True) or {}
    plugin_id = str(data.get('plugin_id') or '').strip()
    action_key = str(data.get('action_key') or '').strip()
    token = request.headers.get('X-Plugin-Token') or data.get('token') or ''
    if not plugin_id or not action_key:
        return jsonify({'ok': False, 'msg': 'plugin_id 和 action_key 必填'}), 400
    if not wf.verify_plugin_event_token(plugin_id, token):
        return jsonify({'ok': False, 'msg': '插件令牌无效'}), 403
    try:
        result = wf.gate_check(
            _db(), plugin_id, action_key,
            event_key=str(data.get('event_key') or ''),
            record_type=str(data.get('record_type') or ''),
            record_id=str(data.get('record_id') or ''),
            business_key=str(data.get('business_key') or ''),
            ttl_minutes=int(data.get('ttl_minutes') or 30),
            issued_by_name=str(data.get('operator_name') or '外部插件'),
        )
    except Exception as e:
        return jsonify({'ok': False, 'msg': '门禁检查失败：%s' % e}), 500
    return jsonify({'ok': True, **result})


@workflow_bp.route('/api/gate/consume', methods=['POST'])
def gate_consume_api():
    """插件凭放行条执行动作后回写结果。

    请求头 X-Plugin-Token；请求体：
    {plugin_id, gate_token, result: succeeded|failed, detail, operator_id, operator_name}
    """
    data = request.get_json(silent=True) or {}
    plugin_id = str(data.get('plugin_id') or '').strip()
    token = request.headers.get('X-Plugin-Token') or data.get('token') or ''
    gate_token = str(data.get('gate_token') or '').strip()
    if not plugin_id or not gate_token:
        return jsonify({'ok': False, 'msg': 'plugin_id 和 gate_token 必填'}), 400
    if not wf.verify_plugin_event_token(plugin_id, token):
        return jsonify({'ok': False, 'msg': '插件令牌无效'}), 403
    row = _db().execute('SELECT plugin_id FROM wf_gate_tokens WHERE token=?', (gate_token,)).fetchone()
    if not row or row['plugin_id'] != plugin_id:
        return jsonify({'ok': False, 'msg': '放行条不存在或不属于该插件'}), 403
    try:
        result = wf.gate_consume(
            _db(), gate_token,
            result=str(data.get('result') or 'succeeded'),
            detail=data.get('detail') if isinstance(data.get('detail'), dict) else {},
            operator_id=data.get('operator_id'),
            operator_name=str(data.get('operator_name') or ''),
        )
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)}), 400
    return jsonify({'ok': True, **result})


@workflow_bp.route('/api/gate/status')
def gate_status_api():
    """插件查询放行条状态（只读，用于排障和页面展示“审批通过、执行失败”）。"""
    plugin_id = str(request.args.get('plugin_id') or '').strip()
    token = request.headers.get('X-Plugin-Token') or request.args.get('token') or ''
    gate_token = str(request.args.get('gate_token') or '').strip()
    if not plugin_id or not gate_token:
        return jsonify({'ok': False, 'msg': 'plugin_id 和 gate_token 必填'}), 400
    if not wf.verify_plugin_event_token(plugin_id, token):
        return jsonify({'ok': False, 'msg': '插件令牌无效'}), 403
    row = _db().execute('SELECT * FROM wf_gate_tokens WHERE token=?', (gate_token,)).fetchone()
    if not row or row['plugin_id'] != plugin_id:
        return jsonify({'ok': False, 'msg': '放行条不存在或不属于该插件'}), 404
    return jsonify({'ok': True, 'gate': wf._gate_row_to_dict(row)})


@workflow_bp.route('/api/rule-preview')
def rule_preview():
    """普通用户看：这次提交会按哪条规则、送谁审批。不改任何数据。"""
    if not session.get('user_id'):
        return jsonify({'ok': False, 'msg': '未登录'}), 401
    plugin_id = (request.args.get('plugin') or '').strip()
    event_key = (request.args.get('event') or '').strip()
    context = {}
    for k in ('project_type', 'product_code', 'product'):
        v = request.args.get(k)
        if v:
            context[k] = v
    if not plugin_id or not event_key:
        return jsonify({'ok': False, 'msg': '参数不完整'}), 400
    db = _db()
    info = wf.event_managed(db, plugin_id, event_key, context)
    if not info:
        return jsonify({'ok': True, 'configured': False,
                        'scope': '', 'steps': []})
    trg = info.get('trigger') or {}
    row, ver = wf.get_current_version(db, trg.get('def_key'))
    definition = json.loads(ver['graph_json']) if ver else {}
    labels = {a['value']: a['label'] for a in wf.actor_options(db, kind='user')}
    role_labels = {a['value']: a['label'] for a in wf.actor_options(db, kind='role')}
    steps = []
    for st in wf.parse_simple_definition(definition).get('steps') or []:
        typ = st.get('assignee_type') or ''
        val = st.get('assignee_value') or ''
        if typ == 'user':
            approver = labels.get(val, val)
        elif typ == 'role':
            approver = role_labels.get(val, val)
        elif typ == 'record_field':
            approver = {'owner': '项目负责人', 'participants': '项目参与人'}.get(val, val)
        elif typ == 'initiator':
            approver = '发起人'
        else:
            approver = val or '待定'
        backup = ''
        if st.get('backup_assignee_type') == 'user' and st.get('backup_assignee_value'):
            backup = labels.get(st.get('backup_assignee_value'), st.get('backup_assignee_value'))
        steps.append({'name': st.get('name') or '审批', 'approver': approver, 'backup': backup})
    scope_type = trg.get('scope_type') or 'all'
    scope_value = trg.get('scope_value') or ''
    return jsonify({'ok': True, 'configured': True,
                    'scope': wf.SCOPE_TYPES.get(scope_type, scope_type) + (('：' + scope_value) if scope_value else ''),
                    'mode': trg.get('mode') or 'auto', 'steps': steps})


@workflow_bp.route('/admin/api/actors')
def admin_actors():
    """审批人搜索数据源：来自平台「用户管理」，支持姓名/账号/部门模糊搜索。"""
    user = _current_user()
    if not user['id']:
        return jsonify({'ok': False, 'msg': '未登录'}), 401
    if user['role'] not in ('platform_admin','admin'):
        return jsonify({'ok': False, 'msg': '仅管理员可用'}), 403
    try:
        items = wf.actor_options(_db(), kind=request.args.get('type') or 'user',
                                 q=request.args.get('q') or '')
        return jsonify({'ok': True, 'items': items})
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)}), 500


@workflow_bp.route('/admin/events')
def admin_events():
    # 旧版“状态变更节点”页保留为高级入口；日常配置走 /admin/rules 审批规则中心
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    return render_template('workflow_events.html',
                           catalog=wf.event_catalog(db),
                           definitions=wf.list_definitions(db),
                           modes=wf.EVENT_MODES,
                           bound_count=len([t for t in wf.list_triggers(db) if int(t['enabled'] or 0)]),
                           queue=wf.queue_rows(db, limit=60),
                           stats=wf.stats(db),
                           user=_current_user())


def _scope_options():
    """可选范围值：产品来自版本规划插件，项目类型来自 WBS。"""
    products = []
    try:
        pdb = get_plugin_db('version_plan')
        try:
            rows = pdb.execute('SELECT code, name FROM version_plan_products ORDER BY code').fetchall()
            products = [{'value': r['code'], 'label': '%s（%s）' % (r['name'] or r['code'], r['code'])} for r in rows]
        finally:
            pdb.close()
    except Exception:
        products = []
    return {'products': products, 'project_types': ['研发项目', '交付项目', '内部项目', '其他项目']}


@workflow_bp.route('/admin/rules')
def admin_rules():
    return _render_admin_center('rules')


@workflow_bp.route('/guide')
def guide():
    """流程指引：普通用户只读，看到每个业务节点该走什么流程、谁会审。"""
    deny = _login_required()
    if deny:
        return deny
    try:
        session['guide_seen'] = True   # v14.2：新手引导第1步打点
    except Exception:
        pass
    db = _db()
    catalog = _decorate_catalog(db, wf.event_catalog(db))
    total_events = configured_events = gate_events = 0
    for g in catalog:
        cfg = 0
        for e in g.get('events') or []:
            total_events += 1
            if e.get('rules'):
                configured_events += 1
                cfg += 1
            if e.get('node_kind') == 'gate':
                gate_events += 1
        g['cfg_count'] = cfg
    return render_template('workflow_guide.html', catalog=catalog,
                           total_events=total_events,
                           configured_events=configured_events,
                           unconfigured_events=total_events - configured_events,
                           gate_events=gate_events,
                           user=_current_user())


@workflow_bp.route('/admin/gates')
def admin_gates():
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    status = (request.args.get('status') or '').strip()
    plugin_id = (request.args.get('plugin_id') or '').strip()
    gates = wf.gate_list(db, plugin_id=plugin_id, status=status, limit=300)
    stats = {
        'allowed': db.execute("SELECT COUNT(*) c FROM wf_gate_tokens WHERE status IN ('issued','used')").fetchone()['c'],
        'pending': db.execute("SELECT COUNT(*) c FROM wf_gate_tokens WHERE status='issued'").fetchone()['c'],
        'used': db.execute("SELECT COUNT(*) c FROM wf_gate_tokens WHERE status='used'").fetchone()['c'],
        'failed': db.execute("SELECT COUNT(*) c FROM wf_gate_tokens WHERE execution_status='failed'").fetchone()['c'],
        'revoked': db.execute("SELECT COUNT(*) c FROM wf_gate_tokens WHERE status='revoked'").fetchone()['c'],
    }
    return render_template('workflow_gates.html', gates=gates, stats=stats,
                           status=status, plugin_id=plugin_id, user=_current_user())


@workflow_bp.route('/admin/gates/export')
def admin_gates_export():
    deny = _admin_required()
    if deny:
        return deny
    csv_text = wf.gate_audit_csv(_db(), limit=2000)
    return Response(csv_text, mimetype='text/csv',
                    headers={'Content-Disposition': 'attachment; filename=gate_audit.csv'})


@workflow_bp.route('/admin/gates/<int:gate_id>/void', methods=['POST'])
def admin_gate_void(gate_id):
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    row = db.execute('SELECT token, status FROM wf_gate_tokens WHERE id=?', (gate_id,)).fetchone()
    if not row:
        flash('放行条不存在，可能已被清理。', 'error')
    else:
        reason = (request.form.get('reason') or '').strip()
        try:
            wf.gate_void(db, row['token'], '管理员手工作废：%s%s' % (session.get('user_name', ''), ('（%s）' % reason) if reason else ''))
            flash('放行条已作废。', 'success')
        except RuntimeError as e:
            # v17.9.42.0：已使用/已作废的放行条不能在页面 500，给出可读原因。
            flash('不能作废：%s' % e, 'error')
    return redirect(url_for('workflow.admin_gates'))


@workflow_bp.route('/admin/settings', methods=['POST'])
def admin_settings():
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    try:
        hours = int(request.form.get('timeout_hours') or 24)
        days = int(request.form.get('retention_days') or 180)
        if not 1 <= hours <= 240:
            raise ValueError('超时提醒时长需在 1-240 小时之间')
        if not 7 <= days <= 3650:
            raise ValueError('流水保留天数需在 7-3650 天之间')
        wf.set_setting(db, 'timeout_hours', str(hours), session.get('user_name', ''))
        wf.set_setting(db, 'retention_days', str(days), session.get('user_name', ''))
        if request.form.get('prune_now') == '1':
            n = wf.prune_event_log(db, keep_days=days, force=True)
            flash('设置已保存，并清理 %d 条过期流水。' % n, 'success')
        else:
            flash('高级设置已保存。', 'success')
    except Exception as e:
        flash('保存设置失败：%s' % e, 'error')
    return redirect(url_for('workflow.admin_home') + '?tab=advanced')


@workflow_bp.route('/admin/policy/<plugin_id>/<event_key>', methods=['POST'])
def admin_event_policy(plugin_id, event_key):
    deny = _admin_required()
    if deny:
        return deny
    try:
        wf.set_event_policy(_db(), plugin_id, event_key,
                            (request.form.get('policy') or '').strip(),
                            actor=session.get('user_name', ''))
        flash('节点未配置策略已更新。', 'success')
    except Exception as e:
        flash('策略更新失败：%s' % e, 'error')
    return redirect(url_for('workflow.admin_rules'))


@workflow_bp.route('/admin/rules/<plugin_id>/<event_key>', methods=['GET', 'POST'])
def admin_rule_edit(plugin_id, event_key):
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    ev = wf.get_event(event_key)
    if not ev or ev.get('plugin') != plugin_id:
        flash('状态变更点不存在', 'error')
        return redirect(url_for('workflow.admin_rules'))
    trigger_id = request.args.get('rule', type=int) or 0
    trigger = db.execute('SELECT * FROM wf_triggers WHERE id=?', (trigger_id,)).fetchone() if trigger_id else None
    def_key = trigger['def_key'] if trigger else ''
    trigger_name = ''
    existing = None
    if def_key:
        row, ver = wf.get_current_version(db, def_key)
        if row:
            trigger_name = row['name'] or def_key
        if ver:
            existing = wf.parse_simple_definition(json.loads(ver['graph_json']))
    error = None
    if request.method == 'POST':
        try:
            name = (request.form.get('rule_name') or '').strip()
            scope_type = (request.form.get('scope_type') or 'all').strip()
            scope_value = (request.form.get('scope_value') or '').strip()
            mode = (request.form.get('mode') or 'auto').strip()
            names = request.form.getlist('step_name')
            values = request.form.getlist('step_assignee_value')
            backups = request.form.getlist('step_backup_value')
            types = request.form.getlist('step_assignee_type')
            modes = request.form.getlist('step_mode')
            counts = request.form.getlist('step_required_count')
            req_comments = request.form.getlist('step_require_comment')
            req_attachments = request.form.getlist('step_require_attachment')
            checklists = request.form.getlist('step_checklist')
            steps = []
            for i, raw_name in enumerate(names):
                value = values[i].strip() if i < len(values) else ''
                if not (raw_name.strip() or value):
                    continue
                stype = types[i] if i < len(types) and types[i] in ('initiator','user','role','record_field','project_participants') else 'user'
                if stype in ('user', 'role', 'record_field') and not value:
                    raise ValueError('第 %d 步请填写审批人/角色/字段' % (i + 1))
                step = {'name': raw_name.strip() or '审批', 'assignee_type': stype,
                        'assignee_value': value,
                        'mode': modes[i] if i < len(modes) and modes[i] in ('single','any','countersign','quota') else 'any',
                        'required_count': int(counts[i]) if i < len(counts) and str(counts[i]).strip().isdigit() else 0,
                        'requirements': {
                            'comment': i < len(req_comments) and req_comments[i] == '1',
                            'attachment': i < len(req_attachments) and req_attachments[i] == '1',
                            'checklist': [x.strip() for x in (checklists[i] if i < len(checklists) else '').splitlines() if x.strip()],
                        },
                        'backup_assignee_type': (types[i] if i < len(types) and types[i] in ('user','role','record_field') else 'user') if (i < len(backups) and backups[i].strip()) else '',
                        'backup_assignee_value': backups[i].strip() if i < len(backups) else ''}
                steps.append(step)
            cond_fields = request.form.getlist('cond_field')
            cond_ops = request.form.getlist('cond_op')
            cond_values = request.form.getlist('cond_value')
            conditions = []
            for i, cf in enumerate(cond_fields):
                cf = (cf or '').strip()
                if not cf:
                    continue
                op = cond_ops[i] if i < len(cond_ops) else 'eq'
                if op not in wf.CONDITION_OPS:
                    raise ValueError('第 %d 条条件的判断方式不支持' % (i + 1))
                conditions.append({'field': cf, 'op': op,
                                   'value': (cond_values[i] if i < len(cond_values) else '').strip()})
            try:
                priority = int(request.form.get('priority') or 0)
            except Exception:
                priority = 0
            if not steps:
                raise ValueError('至少添加一个审批节点')
            if not name:
                raise ValueError('规则名称不能为空')
            action_key = (request.form.get('action_key') or '').strip()
            action = None
            if action_key:
                meta = next((a for a in wf.action_options() if a['key'] == action_key), None)
                if not meta:
                    raise ValueError('写回动作不存在，请刷新重试')
                action = {'key': action_key, 'label': meta['label'], 'plugin': meta['plugin']}
            if trigger:
                new_key = def_key
                old_trigger_id = trigger['id']
            else:
                new_key = wf.generate_def_key(db, name=name, event_key=event_key)
                old_trigger_id = None
            payload = wf.build_simple_definition(new_key, name, steps, action,
                                                 '业务流程', ev.get('description') or ev.get('label'))
            wf.save_definition(db, new_key, name, payload, actor=_current_user()['name'],
                               category='业务流程', description=ev.get('description') or ev.get('label'))
            if old_trigger_id:
                db.execute('DELETE FROM wf_triggers WHERE id=?', (old_trigger_id,))
                db.commit()
            wf.bind_trigger(db, new_key, plugin_id, event_key, mode=mode,
                            actor=_current_user()['name'], scope_type=scope_type, scope_value=scope_value,
                            replace=False, conditions=conditions, rule_name=name, priority=priority)
            flash('审批规则已保存：%s' % ('仅影响之后新提交的业务' if trigger else '已对新提交业务生效'), 'success')
            return redirect(url_for('workflow.admin_rules'))
        except Exception as e:
            error = str(e)
            existing = {'steps': [{'name': n, 'assignee_type': 'user',
                                   'assignee_value': values[i] if i < len(values) else '',
                                   'backup_assignee_type': 'user' if i < len(backups) and backups[i] else '',
                                   'backup_assignee_value': backups[i] if i < len(backups) else '',
                                   'mode': 'any'} for i, n in enumerate(names)], 'action': None}
    # GET prefill
    if not existing:
        existing = {'steps': [{'name': '负责人审批', 'assignee_type': 'user', 'assignee_value': '',
                               'backup_assignee_type': '', 'backup_assignee_value': '', 'mode': 'any'}],
                    'action': {'key': (ev.get('write_back') or {}).get('key') or '',
                               'label': (ev.get('write_back') or {}).get('label') or ''}}
    existing_conditions = wf.parse_conditions(trigger['conditions_json']) if trigger else []
    return render_template('workflow_rule_edit.html', ev=ev, plugin_id=plugin_id,
                           event_key=event_key, trigger=trigger, def_key=def_key,
                           trigger_name=trigger_name,
                           existing=existing, error=error, scopes=wf.SCOPE_TYPES,
                           modes=wf.EVENT_MODES, scope_options=_scope_options(),
                           existing_conditions=existing_conditions, condition_ops=wf.CONDITION_OP_LABELS,
                           cur_priority=(int(trigger['priority'] or 0) if trigger else 0),
                           action_options=wf.action_options(), user=_current_user())


@workflow_bp.route('/admin/trigger/bind', methods=['POST'])
def admin_trigger_bind():
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    try:
        raw = (request.form.get('event') or '').strip()
        plugin_id, event_key = raw.split(':', 1)
        def_key = (request.form.get('def_key') or '').strip()
        if not def_key:
            raise ValueError('请选择要绑定的流程')
        wf.bind_trigger(db, def_key, plugin_id, event_key,
                        mode=request.form.get('mode') or 'confirm', actor=_current_user()['name'])
        flash('已绑定：业务状态变更后按配置进入流程', 'success')
    except Exception as e:
        flash('绑定失败：%s' % e, 'error')
    return redirect(url_for('workflow.admin_events'))


@workflow_bp.route('/admin/events/<plugin_id>/<event_key>/quick', methods=['POST'])
def admin_event_quick(plugin_id, event_key):
    """一键生成推荐流程并绑定，业务人员可直接用。"""
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    try:
        ev = wf.get_event(event_key)
        if not ev or ev['plugin'] != plugin_id:
            raise ValueError('状态变更节点不存在')
        bound = db.execute('SELECT * FROM wf_triggers WHERE plugin_id=? AND event_key=?',
                           (plugin_id, event_key)).fetchone()
        if bound and wf.get_current_version(db, bound['def_key'])[0]:
            return redirect(url_for('workflow.admin_definition', def_key=bound['def_key']))
        payload = wf.build_default_definition_for_event(plugin_id, event_key, db=db)
        wf.save_definition(db, payload['key'], payload['name'], payload,
                           actor=_current_user()['name'], category='业务流程',
                           description=ev.get('description') or ev.get('label'))
        wf.bind_trigger(db, payload['key'], plugin_id, event_key,
                        mode=request.form.get('mode') or 'confirm', actor=_current_user()['name'])
        flash('已生成流程「%s」并绑定，可继续调整审批人' % payload['name'], 'success')
        return redirect(url_for('workflow.admin_definition', def_key=payload['key']))
    except Exception as e:
        flash('生成失败：%s' % e, 'error')
        return redirect(url_for('workflow.admin_events'))


@workflow_bp.route('/admin/trigger/<int:trigger_id>/mode', methods=['POST'])
def admin_trigger_mode(trigger_id):
    deny = _admin_required()
    if deny:
        return deny
    wf.set_trigger_mode(_db(), trigger_id, request.form.get('mode') or 'confirm')
    flash('触发方式已更新', 'success')
    return redirect(url_for('workflow.admin_events'))


@workflow_bp.route('/admin/trigger/<int:trigger_id>/toggle', methods=['POST'])
def admin_trigger_toggle(trigger_id):
    deny = _admin_required()
    if deny:
        return deny
    db = _db()
    row = db.execute('SELECT * FROM wf_triggers WHERE id=?', (trigger_id,)).fetchone()
    if row:
        wf.set_trigger_enabled(db, trigger_id, not int(row['enabled'] or 0))
        flash('已%s该节点的自动接入' % ('启用' if not int(row['enabled'] or 0) else '停用'), 'success')
    return redirect(url_for('workflow.admin_events'))


@workflow_bp.route('/admin/trigger/<int:trigger_id>/delete', methods=['POST'])
def admin_trigger_delete(trigger_id):
    deny = _admin_required()
    if deny:
        return deny
    wf.unbind_trigger(_db(), trigger_id)
    flash('已解绑；该流程仍可在工作台手动发起', 'success')
    return redirect(url_for('workflow.admin_events'))


@workflow_bp.route('/queue/<int:queue_id>/start', methods=['POST'])
def queue_start(queue_id):
    user = _current_user()
    if not user['id']:
        return redirect(url_for('workflow.my_tasks'))
    db = _db()
    item = wf.get_queue_item(db, queue_id)
    if not item:
        flash('待发起记录不存在', 'error')
        return redirect(url_for('workflow.my_tasks'))
    if user['role'] not in ('platform_admin','admin') and item['initiator_id'] and item['initiator_id'] != user['id']:
        flash('只能发起与自己相关的业务审批', 'error')
        return redirect(url_for('workflow.my_tasks'))
    try:
        inst = wf.start_from_queue(db, queue_id, user['id'], user['name'])
        flash('流程已发起，等待审批', 'success')
        return redirect(url_for('workflow.instance', instance_id=inst['id']))
    except Exception as e:
        flash('发起失败：%s' % e, 'error')
        return redirect(url_for('workflow.my_tasks'))


@workflow_bp.route('/queue/<int:queue_id>/ignore', methods=['POST'])
def queue_ignore(queue_id):
    user = _current_user()
    db = _db()
    try:
        wf.ignore_queue(db, queue_id, user['name'])
        flash('已忽略该待发起项', 'success')
    except Exception as e:
        flash('操作失败：%s' % e, 'error')
    return redirect(url_for('workflow.my_tasks'))


@workflow_bp.route('/notification/<int:nid>/open')
def notification_open(nid):
    """工作台通知：标为已读后跳到通知指向的业务页面。"""
    user = _current_user()
    deny = _login_required()
    if deny:
        return deny
    db = _db()
    row = wf.mark_notification_read(db, nid, user['id'])
    if not row:
        flash('通知不存在或不属于当前用户', 'error')
        return redirect(url_for('index'))
    target = (row['url'] or '').strip()
    # v17.11.5.0：业务单挂的审批（转测会签）优先回到业务页，存量通知也一并生效；
    # 其他流程仍用通知里存的审批详情地址。
    try:
        iid = (row['instance_id'] or '').strip() if row['instance_id'] else ''
        if iid:
            inst_row = wf.get_instance(db, iid)
            if inst_row is not None and (inst_row['record_type'] or '') == 'qt_transfer':
                target = wf.business_entry_url(inst_row)
    except Exception:
        pass
    # 只允许站内单斜杠路径；排除 //evil.com、反斜杠绕过等协议相对跳转。
    if (not target.startswith('/') or target.startswith('//')
            or '\\' in target or '\r' in target or '\n' in target):
        target = url_for('workflow.my_tasks')
    return redirect(target)


@workflow_bp.route('/notifications/read-all', methods=['POST'])
def notifications_read_all():
    user = _current_user()
    deny = _login_required()
    if deny:
        return deny
    db = _db()
    n = wf.mark_all_notifications_read(db, user['id'])
    flash('已将 %d 条通知标为已读' % n, 'success')
    return redirect(url_for('index'))
