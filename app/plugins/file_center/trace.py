# -*- coding: utf-8 -*-
"""版本履历 / 需求履历：只读聚合 + 发布时冻结。

原则：
1. 不复制部门测试执行页，测试节点只给跳转；
2. 普通用户不显示缺失/待补提示，缺失信息只在管理员视图出现；
3. 发布评审通过并生成发布终稿时冻结快照，后续改数据不回写；
4. 历史版本首次查看按“事后补档”生成快照，明确标注，不伪装成发布时快照。
"""
import hashlib
import html
import json
import os
import re
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path

from .db import abspath, ensure_schema, now, rel, safe_json
from .report import VERSION_DB, DEMAND_DB, MAIN_DB, build_data
from .sources import _ro, _wbs_status_logs, _wbs_closure

try:
    from status_rules import demand_closed
except ImportError:  # 兼容以包方式启动
    from app.status_rules import demand_closed


def _closed_demand_n(rows):
    """v17.11.4.0：需求是否关闭统一判定，不再用 '关闭' 子串猜。"""
    return sum(1 for d in rows if demand_closed(d.get('status')))

TRACE_DIR = 'data/file_center/traces'
DEPT_DB = 'data/dept_testing.db'
STATUS_TONES = {
    '已创建': 'green', '已纳入': 'green', '已完成': 'green', '已转测': 'green',
    '已归档': 'green', '已发布': 'green', '已关闭': 'green', '已通过': 'green',
    '有条件通过': 'amber', '有条件发布': 'amber', '测试中': 'blue',
    '已提出': 'green', '已确认': 'green',
}
MISSING = object()


def _rows(db, sql, params=()):
    if not os.path.isfile(rel(db)):
        return []
    con = None
    try:
        con = _ro(db)
        return [dict(r) for r in con.execute(sql, params)]
    except Exception:
        return []
    finally:
        if con is not None:
            con.close()


def _one(db, sql, params=()):
    rows = _rows(db, sql, params)
    return rows[0] if rows else {}


def _v(value, dash='—'):
    value = '' if value is None else str(value).strip()
    if value in ('缺失', 'None', 'null', '未记录'):
        return dash
    return value if value else dash


def _short(value, length=46):
    value = re.sub(r'\s+', ' ', str(value or '')).strip()
    return value if len(value) <= length else value[:length - 1] + '…'


def _day(value):
    value = str(value or '').strip()
    return value[:10] if value else ''


def _time(value):
    return str(value or '').strip()


def _tone(status):
    for key, tone in STATUS_TONES.items():
        if key in (status or ''):
            return tone
    if '已锁定' in (status or '') or '完成' in (status or '') or '/ ' in (status or ''):
        return 'green'
    if any(x in (status or '') for x in ('未开始', '待', '准备中', '进行中')):
        return 'blue'
    return 'muted'


def _product_name(product):
    row = _one(VERSION_DB, 'SELECT name, owner FROM version_plan_products WHERE code=?', (product,))
    return row.get('name') or product, row.get('owner') or ''


def _version(product, version):
    return _one(VERSION_DB, 'SELECT * FROM version_plan_versions WHERE product_code=? AND version_no=?',
                (product, version))


def _version_logs(product, version):
    return _rows(VERSION_DB, "SELECT * FROM version_plan_logs WHERE obj_no=? ORDER BY id", (version,))


def _last_log(logs, *words):
    for row in reversed(logs):
        hay = '%s %s %s' % (row.get('action') or '', row.get('detail') or '', row.get('note') or '')
        if all(w in hay for w in words):
            return row
    return {}


def _final_bundle(product, version):
    return _one('data/file_center.db',
                "SELECT * FROM fc_bundles WHERE product_code=? AND version_no=? AND phase='final' "
                "AND status='frozen' ORDER BY id DESC", (product, version))


def _archive_count(bundle):
    if not bundle:
        return 0
    if bundle.get('count') is not None:
        try:
            return int(bundle.get('count') or 0)
        except Exception:
            return 0
    return _bundle_count(bundle)


def _bundle_count(bundle):
    if not bundle:
        return 0
    return int(_one('data/file_center.db', 'SELECT COUNT(*) AS n FROM fc_bundle_items WHERE bundle_id=?',
                    (bundle.get('id'),)).get('n') or 0)


def _test_context(product, version):
    """返回版本主测试任务、轮次、批次、会签单和用例统计。"""
    campaign = _one(DEPT_DB, "SELECT * FROM qt_campaigns WHERE product_code=? AND target_version=? "
                             "ORDER BY id DESC", (product, version))
    if not campaign:
        campaign = _one(DEPT_DB, "SELECT * FROM qt_campaigns WHERE target_version=? ORDER BY id DESC", (version,))
    batch = _one(DEPT_DB, "SELECT * FROM dt_batches WHERE product_code=? AND version_no=? AND source='qt' "
                          "AND batch_no NOT LIKE '%#%' ORDER BY id DESC", (product, version))
    if not batch:
        batch = _one(DEPT_DB, "SELECT * FROM dt_batches WHERE product_code=? AND version_no=? "
                              "ORDER BY id DESC", (product, version))
    round_row = {}
    if batch.get('round_id'):
        round_row = _one(DEPT_DB, 'SELECT * FROM qt_rounds WHERE id=?', (batch['round_id'],))
    if not round_row and campaign.get('id'):
        round_row = _one(DEPT_DB, 'SELECT * FROM qt_rounds WHERE campaign_id=? AND is_release=1 '
                                  'ORDER BY id DESC', (campaign['id'],))
    transfer = {}
    raw_report = {}
    if round_row.get('id'):
        transfer = _one(DEPT_DB, 'SELECT * FROM qt_transfers WHERE round_id=? ORDER BY id DESC',
                        (round_row['id'],))
        raw_report = _one(DEPT_DB, 'SELECT * FROM qt_reports WHERE round_id=? ORDER BY id LIMIT 1',
                          (round_row['id'],))
    exec_rows = []
    if round_row.get('id'):
        exec_rows = _rows(DEPT_DB, 'SELECT * FROM qt_executions WHERE round_id=? ORDER BY id',
                          (round_row['id'],))
    case_ids = []
    try:
        case_ids = json.loads(round_row.get('case_snapshot') or '[]')
    except Exception:
        pass
    total = len(exec_rows) or len(case_ids) or int(batch.get('total') or 0)
    passed = sum(1 for x in exec_rows if (x.get('result') or '') == 'pass')
    failed = sum(1 for x in exec_rows if (x.get('result') or '') in ('fail', 'failed', '不通过'))
    blocked = sum(1 for x in exec_rows if (x.get('result') or '') in ('block', 'blocked', '阻塞'))
    if not exec_rows:
        passed, failed, blocked = int(batch.get('passed') or 0), int(batch.get('failed') or 0), int(batch.get('blocked') or 0)
    return {
        'campaign': campaign, 'round': round_row, 'batch': batch, 'transfer': transfer,
        'raw_report': raw_report,
        'execs': exec_rows, 'total': total, 'passed': passed, 'failed': failed, 'blocked': blocked,
        'notrun': max(0, total - passed - failed - blocked),
    }


def _count(db, sql, params=()):
    row = _one(db, sql, params)
    try:
        return int(row.get('n') or 0)
    except Exception:
        return 0


def version_progress(product, version):
    """版本页卡片用的轻量节点留痕数；口径与履历页 8 个节点一致。

    只数“事情已经发生过”的节点，不把待办、待确认算成完成：
    创建、纳入需求、WBS、转测、会签、测试执行、发布评审提交、终稿归档。
    """
    v = _version(product, version)
    if not v:
        return 0, 8
    demand_n = _count(
        DEMAND_DB,
        "SELECT COUNT(*) AS n FROM demand_order_orders WHERE version_no=? "
        "AND (version_product=? OR COALESCE(version_product,'')='')",
        (version or '', product or ''))
    wbs_n = _count(
        MAIN_DB,
        "SELECT COUNT(*) AS n FROM wbs_tasks WHERE "
        "(version_no=? AND (version_product=? OR COALESCE(version_product,'')='')) "
        "OR project_id IN (SELECT id FROM wbs_projects WHERE version_no=? "
        "AND COALESCE(version_product,'')=?)",
        (version or '', product or '', version or '', product or ''))
    batch = _one(
        DEPT_DB,
        "SELECT * FROM dt_batches WHERE product_code=? AND version_no=? "
        "AND batch_no NOT LIKE '%#%' ORDER BY id DESC",
        (product or '', version or ''))
    transfer = {}
    round_row = {}
    if batch.get('round_id'):
        transfer = _one(DEPT_DB, 'SELECT * FROM qt_transfers WHERE round_id=? ORDER BY id DESC',
                        (batch.get('round_id'),))
        round_row = _one(DEPT_DB, 'SELECT * FROM qt_rounds WHERE id=?', (batch.get('round_id'),))
    conclusion = (round_row.get('conclusion') or batch.get('conclusion') or '')
    test_happened = bool(batch and (batch.get('completed_at') or round_row.get('completed_at')
                                    or (conclusion and not any(x in conclusion for x in ('待', '中', '未')))))
    review_happened = bool(
        v.get('release_review_submitted_at') or v.get('release_review_at')
        or (v.get('release_review_status') or '') in ('已通过', '有条件通过', '待评审', '已驳回'))
    flags = [
        bool(_time(v.get('created_at') or v.get('frozen_at'))),
        bool(demand_n or v.get('scope_frozen_at')),
        bool(wbs_n),
        bool(batch),
        bool(_time(transfer.get('dev_confirm_at')) and _time(transfer.get('test_accept_at'))),
        test_happened,
        review_happened,
        bool(_final_bundle(product, version)),
    ]
    return sum(1 for x in flags if x), len(flags)


def version_progress_bulk(rows):
    """版本列表用：一次把全部版本的 8 个留痕节点算完。

    以前每个版本要开 6 条独立 SQL（56 个版本 = 336 条），在 Windows + 杀软环境里
    每条查询都伴随文件扫描，整页能拖到 7 秒。这里改成 8 条聚合查询，口径与
    version_progress 完全一致：只数“已经发生过”的节点。
    """
    out = {}
    if not rows:
        return out
    keys = {(r.get('product_code') or '', r.get('version_no') or '') for r in rows}
    if not any(v for _, v in keys):
        return {k: (0, 8) for k in keys}

    demand_products = {}
    for r in _rows(DEMAND_DB, "SELECT version_no, version_product FROM demand_order_orders "
                             "WHERE COALESCE(version_no,'')<>''"):
        demand_products.setdefault(r['version_no'] or '', set()).add(r['version_product'] or '')

    task_products = {}
    for r in _rows(MAIN_DB, "SELECT version_no, version_product FROM wbs_tasks "
                            "WHERE COALESCE(version_no,'')<>''"):
        task_products.setdefault(r['version_no'] or '', set()).add(r['version_product'] or '')

    proj_tasks = {}
    for r in _rows(MAIN_DB, "SELECT p.version_no AS v, p.version_product AS p, COUNT(t.id) AS n "
                            "FROM wbs_projects p LEFT JOIN wbs_tasks t ON t.project_id=p.id "
                            "WHERE COALESCE(p.version_no,'')<>'' GROUP BY 1,2"):
        proj_tasks[(r['p'] or '', r['v'] or '')] = int(r['n'] or 0)

    batches = {}
    for r in _rows(DEPT_DB, "SELECT * FROM dt_batches WHERE COALESCE(batch_no,'') NOT LIKE '%#%' "
                            "ORDER BY id DESC"):
        batches.setdefault((r.get('product_code') or '', r.get('version_no') or ''), r)

    round_ids = sorted({b.get('round_id') for b in batches.values() if b.get('round_id')})
    rounds, transfers = {}, {}
    if round_ids:
        marks = ','.join('?' * len(round_ids))
        for r in _rows(DEPT_DB, 'SELECT * FROM qt_rounds WHERE id IN (%s)' % marks, tuple(round_ids)):
            rounds[r['id']] = r
        for r in _rows(DEPT_DB, 'SELECT * FROM qt_transfers WHERE round_id IN (%s) ORDER BY id DESC' % marks,
                       tuple(round_ids)):
            transfers.setdefault(r['round_id'], r)

    finals = {}
    for r in _rows('data/file_center.db', "SELECT * FROM fc_bundles WHERE phase='final' AND status='frozen' "
                                         'ORDER BY id DESC'):
        finals.setdefault((r.get('product_code') or '', r.get('version_no') or ''), r)

    for key in keys:
        product, version = key
        if not version:
            out[key] = (0, 8)
            continue
        products = demand_products.get(version, set())
        demand_n = 1 if (product in products or '' in products) else 0
        products = task_products.get(version, set())
        wbs_n = 1 if ((product in products or '' in products) or proj_tasks.get((product, version), 0) > 0) else 0
        batch = batches.get(key) or {}
        round_row = rounds.get(batch.get('round_id')) or {}
        transfer = transfers.get(batch.get('round_id')) or {}
        conclusion = round_row.get('conclusion') or batch.get('conclusion') or ''
        test_happened = bool(batch and (batch.get('completed_at') or round_row.get('completed_at')
                                        or (conclusion and not any(x in conclusion for x in ('待', '中', '未')))))
        row = next((r for r in rows
                    if (r.get('product_code') or '') == product and (r.get('version_no') or '') == version), {})
        review_happened = bool(
            row.get('release_review_submitted_at') or row.get('release_review_at')
            or (row.get('release_review_status') or '') in ('已通过', '有条件通过', '待评审', '已驳回'))
        flags = [
            bool(_time(row.get('created_at') or row.get('frozen_at'))),
            bool(demand_n or row.get('scope_frozen_at')),
            bool(wbs_n),
            bool(batch),
            bool(_time(transfer.get('dev_confirm_at')) and _time(transfer.get('test_accept_at'))),
            test_happened,
            review_happened,
            bool(finals.get(key)),
        ]
        out[key] = (sum(1 for x in flags if x), len(flags))
    return out


def _integrity_badge(file_ids=(), bundle_ids=(), trace_ids=()):
    """履历头部那一行：这份履历引用的证据，现在是否还是当初那份。"""
    try:
        from . import integrity as integrity_mod
        st = integrity_mod.trace_verify(file_ids, bundle_ids, trace_ids)
    except Exception:
        return {}
    if not st.get('total'):
        return {}
    total, ok, bad = st['total'], st['ok'], st['missing'] + st['mismatch'] + st['error']
    if st['unchecked'] >= total:
        label = '证据未核验 · 引用 %d 项' % total
    elif bad:
        label = '证据异常 %d 项 · 核验通过 %d/%d' % (bad, ok, total)
    else:
        label = '证据核验通过 %d/%d' % (ok, total)
    st['label'] = label
    return st


def _stage(no, title, sub, status, time_value, actor, body, details=None, chips=None,
           actions=None, table=None, missing_note='', tables=None):
    details = details or []
    normalized = []
    for item in details:
        if isinstance(item, (list, tuple)):
            label, value = item[0], item[1]
            absent = len(item) > 2 and item[2] == 'missing'
        else:
            label, value, absent = item.get('label'), item.get('value'), item.get('missing')
        normalized.append({'label': label, 'value': '—' if absent else _v(value), 'missing': bool(absent)})
    all_tables = list(tables or [])
    if table and table.get('rows'):
        all_tables.insert(0, table)
    return {
        'no': no, 'title': title, 'sub': sub, 'status': status, 'tone': _tone(status),
        'time': _v(time_value), 'actor': _v(actor), 'body': body, 'details': normalized,
        'chips': chips or [], 'actions': actions or [], 'table': table or None,
        'tables': [t for t in all_tables if t and t.get('rows')],
        'missing_note': missing_note,
    }


def _chip(text, tone='muted'):
    return {'text': text, 'tone': tone}


def _action(label, target, tone='soft'):
    return {'label': label, 'target': target, 'tone': tone}


def _version_stages(product, version, report, test, wbs, demands, bundle, logs):
    v = report
    pname, owner = _product_name(product)
    transfer = test.get('transfer') or {}
    batch = test.get('batch') or {}
    campaign = test.get('campaign') or {}
    round_row = test.get('round') or {}
    created = _time(v.get('created_at') or v.get('frozen_at'))
    include_log = _last_log(logs, '纳入')
    wbs_end = max([_time(w.get('actual_end')) for w in wbs if _time(w.get('actual_end'))], default='')
    wbs_missing = [w for w in wbs if _time(w.get('actual_start')) in ('', '缺失')
                   or _time(w.get('actual_end')) in ('', '缺失')]
    confirm_times = [_time(transfer.get('dev_confirm_at')), _time(transfer.get('test_accept_at'))]
    reviewed_at = _time(v.get('release_review_at'))
    submitted_at = _time(v.get('release_review_submitted_at'))
    review_at = reviewed_at or submitted_at
    archive_at = _time(bundle.get('frozen_at') or bundle.get('generated_at'))
    test_status = (round_row.get('conclusion') or batch.get('conclusion') or '')
    test_conclusion_done = bool(test_status and not any(x in test_status for x in ('待', '中', '未')))
    test_complete = bool(batch and (batch.get('completed_at') or round_row.get('completed_at')
                                    or test_conclusion_done))
    review_status = v.get('release_review_status') or ''
    released = v.get('released_at') or ''
    # 原始报告的事实来源是 qt_reports；不能只看终稿包 evidence，否则报告已生成也会被判缺失。
    report_ok = bool((test.get('raw_report') or {}).get('id')) or any(
        (e.get('type') or '') == '测试报告' for e in (report.get('evidence') or []))
    test_complete = test_complete or report_ok
    total = test.get('total') or 0
    passed = test.get('passed') or 0
    failed = test.get('failed') or 0
    blocked = test.get('blocked') or 0
    version_status = v.get('status') or ''
    in_test = version_status in ('测试中', '待发布评审', '已发布', '已归档')
    published = version_status in ('已发布', '已归档')
    test_note = ''
    if failed or blocked:
        test_note = '%d 条失败/阻塞 · 作为遗留风险进入发布评审' % (failed + blocked)
    test_missing = []
    if in_test and not batch:
        test_missing.append('版本已进入测试，但没有找到转测单或批次')
    elif batch:
        if total and not (test.get('execs') or []):
            test_missing.append('版本已进入测试，但没有找到用例执行记录')
        if not report_ok:
            test_missing.append('部门测试原始报告未归档')
    raw_report = test.get('raw_report') or {}
    report_title = raw_report.get('title') or ('部门测试原始报告' if report_ok else '')
    report_conclusion = raw_report.get('conclusion') or raw_report.get('result') or ''
    review_checks = report.get('checks') or []
    review_signoffs = report.get('signoffs') or []
    if reviewed_at and review_status in ('已通过', '有条件通过', '已驳回'):
        review_record = '已回填'
    elif review_status == '待评审':
        review_record = '会后回填'
    else:
        review_record = '—'
    stages = [
        _stage(1, '创建版本', '版本范围、类型和基线确认', '已创建', created, v.get('frozen_by') or owner,
               '版本 %s 在 %s 下创建，基线为 %s。' % (version, pname, _v(v.get('base_version_no'))),
               [('版本号', version), ('产品', pname), ('版本类型', v.get('vtype') or '迭代'),
                ('基线', v.get('base_version_no')), ('创建时间', created)],
               [_chip('版本范围已确认', 'green') if v.get('scope_frozen_at') else _chip('范围未冻结', 'amber')],
               missing_note='创建时间或创建人未记录' if not created or not (v.get('frozen_by') or owner) else ''),
        _stage(2, '纳入需求', '把通过评审的需求放进版本',
               '已纳入' if (demands or v.get('scope_frozen_at')) else '未纳入', include_log.get('created_at') or '',
               include_log.get('operator') or '',
               ('版本范围共 %d 条需求，其中未关闭 %d 条。' % (len(demands), len(demands) - _closed_demand_n(demands))
                if demands else '尚未纳入需求，版本范围还是空的。'),
               [('纳入需求', '%d 条' % len(demands)), ('已关闭', '%d 条' % _closed_demand_n(demands)),
                ('纳入动作', include_log.get('action') or '—')],
               [_chip('需求范围已锁定', 'green') if v.get('scope_frozen_at') else _chip('范围待锁定', 'amber')],
               table={'columns': ['需求单号', '标题', '负责人', '状态'],
                      'rows': [[_v(d.get('no')), _v(_short(d.get('title'), 26)), _v(d.get('owner')), _v(d.get('status'))]
                               for d in demands[:20]] +
                              ([['…', '还有 %d 条需求，见下方需求矩阵' % (len(demands) - 20), '', '']] if len(demands) > 20 else [])},
               missing_note='需求范围存在，但没有找到“纳入版本”动作日志' if demands and not include_log else ''),
        _stage(3, 'WBS 分解', '把版本需求拆成可交付任务',
               ('%d/%d 完成' % (sum(1 for w in wbs if (w.get('status') or '') == '已完成'), len(wbs))) if wbs else '未分解',
               wbs_end, '、'.join(sorted({w.get('owner') or '' for w in wbs if w.get('owner')})) or '',
               ('版本范围展开为 %d 个 WBS 任务，按任务状态日志还原实际起止。' % len(wbs))
               if wbs else '尚未关联 WBS；不强制，后续可补。',
               [('WBS 关联', ('已关联 %d 个任务' % len(wbs)) if wbs else '未关联（不强制）'),
                ('任务总数', '%d 个' % len(wbs)), ('已完成', '%d 个' % sum(1 for w in wbs if (w.get('status') or '') == '已完成')),
                ('实际完成', wbs_end), ('时间来源', 'WBS 操作日志')],
               ([_chip('计划与实际对照', 'blue')] if wbs else [_chip('未关联 WBS（不强制）', 'muted')]),
               table={'columns': ['WBS', '任务', '负责人', '状态', '计划', '实际'],
                      'rows': [[_v(w.get('wbs_code')), _v(w.get('name')), _v(w.get('owner')), _v(w.get('status')),
                                '%s → %s' % (_v(w.get('plan_start')), _v(w.get('plan_end'))),
                                '%s → %s' % (_v(w.get('actual_start')), _v(w.get('actual_end')))] for w in wbs]},
               missing_note='%d 个 WBS 任务缺实际开始或完成时间，普通视图显示“—”，不补造' % len(wbs_missing) if wbs_missing else ''),
        _stage(4, '发起转测', '版本交给部门测试承接', '已转测' if batch else '未转测',
               batch.get('created_at') or campaign.get('created_at') if batch else '',
               (campaign.get('created_by') or batch.get('created_by') or '') if batch else '',
               ('部门测试任务「%s」已承接，批次 %s。' % (_v(campaign.get('name')), _v(batch.get('batch_no')))
                if batch else '尚未进入部门测试，转测后自动生成测试任务。'),
               [('测试任务', campaign.get('name')), ('批次', batch.get('batch_no')),
                ('测试负责人', campaign.get('owner') or batch.get('test_owner')),
                ('提交时间', batch.get('created_at'))],
               [_chip('版本范围随转测带出', 'green') if transfer else _chip('转测单待确认', 'amber')],
               [_action('查看测试任务', 'task'), _action('查看转测单', 'transfer')],
               missing_note=('版本已进入测试，但没有找到转测单或批次' if (in_test and not batch)
                             else ('批次已生成，但没有找到转测单' if (batch and not transfer) else ''))),
        _stage(5, '转测会签', '研发确认 + 测试接收', '已确认' if all(confirm_times) else ('未转测' if not transfer else '—'),
               max(confirm_times) if all(confirm_times) else '',
               (transfer.get('dev_confirm_by') or transfer.get('test_accept_by') or '') if transfer else '',
               ('研发会签：%s；测试接收：%s。' % (_v(transfer.get('dev_confirm_by')), _v(transfer.get('test_accept_by')))
                if transfer else '尚未转测，无需会签。'),
               [('研发确认', transfer.get('dev_confirm_by')), ('研发确认时间', transfer.get('dev_confirm_at')),
                ('测试接收', transfer.get('test_accept_by')), ('测试接收时间', transfer.get('test_accept_at'))],
               [_chip('会签已完成', 'green') if all(confirm_times) else _chip('会签待确认', 'amber')],
               missing_note='研发会签或测试接收时间未记录' if (transfer and not all(confirm_times)) else ''),
        _stage(6, '测试执行并完成', '用例、缺陷、报告、被测产物归档', test_status or ('未进入测试' if not in_test else '—'),
               (batch.get('completed_at') or round_row.get('completed_at') or '') if batch else '',
               (campaign.get('owner') or batch.get('test_owner') or '') if batch else '',
               ('本轮 %d 条用例：%d 通过、%d 失败、%d 阻塞。批次结论为“%s”，轮次结论为“%s”。' % (
                   total, passed, failed, blocked, _v(batch.get('conclusion')), _v(round_row.get('conclusion')))
                if batch else '尚未进入测试，暂无用例执行记录。'),
               [('测试批次', batch.get('batch_no')),
                ('用例范围', '%d 条 · %d 通过 / %d 失败 / %d 阻塞' % (total, passed, failed, blocked)),
                ('批次结论', batch.get('conclusion')), ('轮次结论', round_row.get('conclusion')),
                ('失败项', test_note or '无'),
                ('测试报告', report_title, 'missing' if not report_ok else ''),
                ('报告结论', report_conclusion, 'missing' if report_ok and not report_conclusion else '')],
               [_chip('批次：%s' % _v(batch.get('conclusion')), 'red' if '不通过' in (batch.get('conclusion') or '') else 'amber'),
                _chip('轮次：%s' % _v(round_row.get('conclusion')), 'amber'),
                _chip('%d 阻塞' % blocked)] + ([_chip('原始报告已归档', 'blue')] if report_ok else []),
               [_action('查看测试任务详情', 'task', 'primary'), _action('查看用例范围', 'exec'),
                _action('查看测试批次', 'batch'), _action('查看测试报告', 'report')],
               missing_note='；'.join(test_missing),
               table={'columns': ['批次', '用例执行', '批次结论'], 'rows': [[_v(batch.get('batch_no')),
                       '%d 条 · %d 通过 / %d 失败' % (total, passed, failed), _v(batch.get('conclusion'))]] if batch else []},
               tables=[t for t in [_defect_stage_table(_version_defects(product, version, round_row, campaign))] if t]),
        _stage(7, '发布评审', '按原始结论决定能否发布', review_status or ('未提交' if version_status in ('待发布评审', '已发布') else '—'), review_at,
               v.get('release_review_by') or v.get('release_reviewer') or '',
               ((('发布类型：%s。' % v.get('release_type')) if v.get('release_type') else '')
                + _short(v.get('release_review_note'), 80)
                if reviewed_at else
                ('已提交评审，等待产品负责人确认；评审记录在评审会后回填。' if submitted_at
                 else '发布评审尚未提交；评审记录在评审会结束后回填，评审前不要求上传。')),
               [('发布评审', review_status), ('评审人', v.get('release_review_by') or v.get('release_reviewer')),
                ('提交人', v.get('release_review_submitted_by')),
                ('提交时间', submitted_at), ('评审时间', reviewed_at), ('评审记录', review_record),
                ('检查项', '%d 项' % len(review_checks)), ('签核', '%d 人' % len(review_signoffs)),
                ('发布结论', v.get('release_type')), ('发布时间', released)],
               [_chip('评审已通过', 'green') if review_status in ('已通过', '有条件通过') else _chip('评审待完成', 'amber'),
                _chip('评审记录：%s' % review_record), _chip('%d 个检查项' % len(review_checks)),
                _chip('%d 个签核' % len(review_signoffs))],
               [_action('查看发布评审', 'release_review')],
               missing_note=(('评审已通过，历史版本未记录评审意见' if version_status in ('已发布', '已归档')
                              else '评审已通过，但评审记录未回填')
                             if (review_status in ('已通过', '有条件通过') and not (review_checks or review_signoffs))
                             else ('发布评审时间或评审人未记录' if (version_status in ('待发布评审', '已发布') and not review_at) else ''))),
        _stage(8, '资料归档', '发布终稿包冻结并归档', '已归档' if bundle else ('未生成' if published else '—'), archive_at,
               bundle.get('created_by') or '',
               ('发布终稿包 %s，%d 个文件；版本履历、需求履历、方案与测试方案一并进入包内。' % (
                   _v(bundle.get('bundle_no')), _archive_count(bundle))
                if bundle else '尚未发布，发布评审通过后生成终稿并归档。'),
               [('发布终稿', bundle.get('bundle_no')), ('资料状态', '已冻结' if bundle else '—'),
                ('文件数', '%d 个' % _archive_count(bundle)), ('归档时间', archive_at)],
               [_chip('发布终稿已冻结', 'green') if bundle else _chip('终稿未生成', 'amber')],
               [_action('打开资料包', 'bundle')] if bundle else [],
               missing_note='版本已发布，但没有找到发布终稿包；历史版本可补档' if (published and not bundle) else ''),
    ]
    happened = [
        bool(created),
        bool(demands or v.get('scope_frozen_at')),
        bool(wbs),
        bool(batch),
        bool(all(confirm_times)),
        test_complete,
        bool(review_at or review_status not in ('', '未提交')),
        bool(bundle),
    ]
    for stage, ok in zip(stages, happened):
        stage['happened'] = ok
    return stages


def _matrix(demands):
    rows = []
    for d in demands:
        try:
            dd = build_demand(d.get('no'))
        except Exception:
            dd = {}
        stages = dd.get('stages') or []
        if stages:
            cells = [{'tone': s.get('tone') or 'muted', 'title': s.get('title') or ''} for s in stages]
        else:
            cells = [{'tone': 'muted', 'title': '—'} for _ in range(8)]
        rows.append({'no': d.get('no'), 'title': d.get('title') or '', 'cells': cells,
                     'status': d.get('status') or '', 'tone': _tone(d.get('status'))})
    return rows


def build_version(product, version, admin=False, archive=None):
    v = _version(product, version)
    if not v:
        return None
    try:
        report = build_data(product, version)
    except Exception:
        report = {'demands': [], 'wbs': [], 'checks': [], 'signoffs': []}
    demands = report.get('demands') or []
    wbs = report.get('wbs') or []
    test = _test_context(product, version)
    bundle = archive or _final_bundle(product, version)
    logs = _version_logs(product, version)
    stages = _version_stages(product, version, v, test, wbs, demands, bundle, logs)
    pname, owner = _product_name(product)
    missing = [s['missing_note'] for s in stages if s.get('missing_note')]
    test_total = test.get('total') or 0
    test_pass = test.get('passed') or 0
    done_count = sum(1 for s in stages if s.get('happened'))
    stage_total = len(stages)
    metrics = [
        {'label': '版本节点', 'value': '%d / %d' % (done_count, stage_total),
         'note': ('过程节点已齐' if done_count == stage_total
                  else ('尚未开始' if done_count == 0 else '还有 %d 个节点未留痕' % (stage_total - done_count))),
         'tone': 'green' if done_count == stage_total else ('blue' if done_count else 'muted')},
        {'label': '需求范围', 'value': '%d 条' % len(demands),
         'note': '%d 条已关闭' % _closed_demand_n(demands), 'tone': 'blue'},
        {'label': '测试结果', 'value': '%d / %d' % (test_pass, test_total) if test_total else '—',
         'note': '%s · %s' % (_v(test.get('batch', {}).get('conclusion')), _v(test.get('round', {}).get('conclusion'))) if test_total else '暂无测试批次',
         'tone': 'amber' if test.get('failed') else 'green'},
        {'label': '归档包', 'value': '%d 件' % _archive_count(bundle) if bundle else '—',
         'note': '发布终稿 · %s' % ('已冻结' if bundle else '未生成'), 'tone': 'green' if bundle else 'muted'},
    ]
    meta = [
        ('产品', pname + '（%s）' % product), ('版本状态', v.get('status') or '—'),
        ('发布日期' if v.get('status') in ('已发布', '已归档') else '计划发布',
         (v.get('released_at') or v.get('release_date')) or '—'), ('创建时间', v.get('created_at') or '—'),
        ('需求范围', '%d 条' % len(demands)), ('发布评审', v.get('release_review_status') or '—'),
        ('归档编号', bundle.get('bundle_no') or '—'), ('归档时间', bundle.get('frozen_at') or bundle.get('generated_at') or '—'),
    ]
    return {
        'kind': 'version', 'key': 'version:%s:%s' % (product, version),
        'title': '%s %s 版本履历' % (pname, version),
        'subtitle': '版本创建、需求纳入、WBS、转测、测试、评审和归档的全过程；归档后只读，不回写。',
        'eyebrow': 'VERSION TRACE', 'status_label': v.get('status') or '版本',
        'status_tone': _tone(v.get('status')), 'meta': meta, 'metrics': metrics,
        'stages': stages, 'matrix': _matrix(demands), 'missing': missing if admin else [],
        'admin': admin, 'product_code': product, 'version_no': version, 'demand_no': '',
        'frozen': False, 'snapshot_no': '', 'source': 'live', 'generated_at': now(),
        'archive': {'id': bundle.get('id') if bundle else 0,
                    'bundle': (bundle.get('bundle_no') or bundle.get('no')) if bundle else '',
                    'count': _archive_count(bundle) if bundle else 0,
                    'status': '完整' if bundle else '未生成'},
        'demand_links': [{'no': d.get('no'), 'title': d.get('title') or '', 'status': d.get('status') or '',
                          'tone': _tone(d.get('status')),
                          'href': '/file_center/traces/demand/%s' % d.get('no')} for d in demands],
        'integrity': _integrity_badge(
            file_ids=[r['file_id'] for r in _rows(
                'data/file_center.db', 'SELECT i.file_id FROM fc_bundle_items i JOIN fc_bundles b ON b.id=i.bundle_id '
                                       'WHERE b.product_code=? AND b.version_no=?', (product, version))],
            bundle_ids=[r['id'] for r in _rows(
                'data/file_center.db', 'SELECT id FROM fc_bundles WHERE product_code=? AND version_no=?',
                (product, version))],
            trace_ids=[r['id'] for r in _rows(
                'data/file_center.db', "SELECT id FROM fc_traces WHERE kind='version' "
                                       'AND product_code=? AND version_no=?', (product, version))]),
    }


def _demand_scheme(order):
    # 老数据 is_current 可能是 NULL/0，标记优先、其次最新一行，避免追溯页读不到方案。
    return _one(DEMAND_DB, 'SELECT * FROM demand_order_schemes WHERE order_id=? '
                           'ORDER BY COALESCE(is_current,0) DESC, id DESC LIMIT 1',
                (order.get('id'),))


def _demand_timeline(order):
    return _rows(DEMAND_DB, 'SELECT * FROM demand_order_timeline WHERE order_id=? ORDER BY id', (order.get('id'),))


def _demand_wbs(order):
    no = order.get('no') or ''
    rows = _rows(MAIN_DB, 'SELECT * FROM wbs_tasks WHERE demand_no=? ORDER BY id', (no,))
    if not rows and order.get('wbs_project_id'):
        rows = _rows(MAIN_DB, 'SELECT * FROM wbs_tasks WHERE project_id=? ORDER BY id', (order.get('wbs_project_id'),))
    logs = {}
    if rows:
        con = _ro(MAIN_DB)
        try:
            logs = _wbs_status_logs(con)
        finally:
            con.close()
    out = []
    for t in rows:
        h = _wbs_closure(t, logs.get(t.get('id'), []))
        out.append({'id': t.get('id'), 'wbs_code': t.get('wbs_code') or '', 'name': t.get('name') or '',
                    'owner': t.get('owner') or '', 'status': t.get('status') or '',
                    'plan_start': _day(t.get('plan_start')), 'plan_end': _day(t.get('plan_end')),
                    'actual_start': '' if (h.get('actual_start') or '') in ('', '缺失') else h.get('actual_start'),
                    'actual_end': '' if (h.get('actual_end') or '') in ('', '缺失') else h.get('actual_end'),
                    'closure': h.get('closure') or ''})
    return out


def _demand_cases(order):
    no = order.get('no') or ''
    rows = _rows(DEPT_DB, 'SELECT * FROM qt_cases WHERE demand_no=? AND COALESCE(deleted_at, "")="" ORDER BY id', (no,))
    return rows


def _demand_test(order):
    no = order.get('no') or ''
    reqs = _rows(DEPT_DB, 'SELECT * FROM qt_requirements WHERE demand_no=? AND COALESCE(deleted_at, "")="" ORDER BY id', (no,))
    round_row = {}
    for req in reqs:
        candidates = _rows(DEPT_DB, 'SELECT r.* FROM qt_iter_reqs ir JOIN qt_rounds r ON r.id=ir.round_id '
                                   'WHERE ir.requirement_id=? ORDER BY r.is_release DESC, '
                                   '(CASE WHEN r.status IN ("已完成","已归档") THEN 1 ELSE 0 END) DESC, '
                                   'r.id DESC', (req.get('id'),))
        if candidates:
            round_row = candidates[0]
            break
    if not round_row and order.get('version_no'):
        round_row = _one(DEPT_DB, "SELECT r.* FROM qt_rounds r JOIN dt_batches b ON b.round_id=r.id "
                                 "WHERE b.product_code=? AND b.version_no=? AND b.source='qt' ORDER BY r.id DESC",
                         (order.get('version_product') or order.get('product_code'), order.get('version_no')))
    batch = {}
    if round_row.get('batch_id'):
        batch = _one(DEPT_DB, 'SELECT * FROM dt_batches WHERE id=?', (round_row['batch_id'],))
    elif round_row.get('id'):
        batch = _one(DEPT_DB, "SELECT * FROM dt_batches WHERE round_id=? ORDER BY id DESC", (round_row['id'],))
    execs = _rows(DEPT_DB, 'SELECT * FROM qt_executions WHERE round_id=? ORDER BY id', (round_row.get('id'),)) if round_row.get('id') else []
    case_ids = []
    try:
        case_ids = json.loads(round_row.get('case_snapshot') or '[]')
    except Exception:
        pass
    if not case_ids and round_row.get('id'):
        case_ids = [r.get('case_id') for r in _rows(DEPT_DB, 'SELECT case_id FROM qt_iter_cases WHERE round_id=?', (round_row['id'],))]
    cases = _rows(DEPT_DB, 'SELECT * FROM qt_cases WHERE id IN (%s)' % ','.join(['?'] * len(case_ids)), tuple(case_ids)) if case_ids else []
    total = len(execs) or len(case_ids)
    passed = sum(1 for x in execs if (x.get('result') or '') == 'pass')
    failed = sum(1 for x in execs if (x.get('result') or '') in ('fail', 'failed', '不通过'))
    blocked = sum(1 for x in execs if (x.get('result') or '') in ('block', 'blocked', '阻塞'))
    campaign = _one(DEPT_DB, 'SELECT * FROM qt_campaigns WHERE id=?', (batch.get('campaign_id'),)) if batch.get('campaign_id') else {}
    raw_report = _one(DEPT_DB, 'SELECT * FROM qt_reports WHERE round_id=? ORDER BY id LIMIT 1',
                      (round_row.get('id'),)) if round_row.get('id') else {}
    return {'round': round_row, 'batch': batch, 'campaign': campaign, 'execs': execs, 'cases': cases,
            'raw_report': raw_report, 'total': total, 'passed': passed, 'failed': failed,
            'blocked': blocked}


def _defects_of(round_row, campaign, req_ids=(), limit=12):
    """这一轮测试里登记的缺陷：回填进履历，避免“失败项 1 条”却看不到是哪条。"""
    conds, args = [], []
    rid = (round_row or {}).get('id') or 0
    cid = (campaign or {}).get('id') or 0
    if rid:
        conds.append('round_id=?')
        args.append(rid)
    if cid:
        conds.append('campaign_id=?')
        args.append(cid)
    ids = [x for x in (req_ids or []) if x]
    if ids:
        conds.append('requirement_id IN (%s)' % ','.join(['?'] * len(ids)))
        args.extend(ids)
    if not conds:
        return []
    sql = ('SELECT * FROM qt_defects WHERE (%s) AND COALESCE(status,\'\')<>\'已删除\' '
           'ORDER BY (CASE severity WHEN "致命" THEN 0 WHEN "严重" THEN 1 WHEN "一般" THEN 2 ELSE 3 END), id'
           % ' OR '.join(conds))
    return _rows(DEPT_DB, sql, tuple(args))[:limit]


def _defect_stage_table(defects, total_hint=''):
    if not defects:
        return None
    rows = [[_v(d.get('bug_no') or ('#%s' % d.get('id'))), _short(d.get('description'), 40),
             _v(d.get('severity')), _v(d.get('status'))] for d in defects]
    return {'caption': '本轮缺陷 %d 条%s' % (len(defects), total_hint),
            'columns': ['缺陷号', '问题', '严重级', '状态'], 'rows': rows,
            'href': '/dept_testing/defects'}


def _version_defects(product, version, round_row, campaign):
    """版本履历里的缺陷：按版本范围内的需求 + 本轮批次收口。"""
    nos = [r.get('no') for r in _rows(DEMAND_DB, 'SELECT no,version_product,product_code FROM demand_order_orders '
                                             'WHERE version_no=?', (version,))
           if (r.get('version_product') or r.get('product_code') or '') == product and r.get('no')]
    req_ids = []
    if nos:
        ph = ','.join(['?'] * len(nos))
        req_ids = [r['id'] for r in _rows(DEPT_DB, 'SELECT id FROM qt_requirements WHERE demand_no IN (%s) '
                                                  'AND COALESCE(deleted_at, "")=""' % ph, tuple(nos))]
    return _defects_of(round_row or {}, campaign or {}, req_ids, limit=8)


def _demand_release(order):
    if not order.get('version_no'):
        return {}
    return _version(order.get('version_product') or order.get('product_code') or '', order.get('version_no'))


def build_demand(no, admin=False):
    order = _one(DEMAND_DB, 'SELECT * FROM demand_order_orders WHERE no=?', (no,))
    if not order:
        return None
    scheme = _demand_scheme(order)
    timeline = _demand_timeline(order)
    wbs = _demand_wbs(order)
    cases = _demand_cases(order)
    test = _demand_test(order)
    req_ids = [r.get('id') for r in _rows(DEPT_DB, 'SELECT id FROM qt_requirements WHERE demand_no=? '
                                          'AND COALESCE(deleted_at, "")=""', (order.get('no') or '',))]
    defects = _defects_of(test.get('round') or {}, test.get('campaign') or {}, req_ids)
    defect_table = _defect_stage_table(defects)
    release = _demand_release(order)
    version = order.get('version_no') or ''
    product = order.get('version_product') or order.get('product_code') or ''
    pname, _ = _product_name(product) if product else (product, '')
    review_at = _time(order.get('reviewed_at'))
    scheme_lock = _time(scheme.get('locked_at')) or _time(order.get('scheme_output_date'))
    plan_lock = _time(scheme.get('test_plan_locked_at')) or _time(order.get('test_plan_output_date'))
    include_tl = next((x for x in reversed(timeline) if '版本' in (x.get('action') or '') or '纳入' in (x.get('action') or '')), {})
    wbs_done = [w for w in wbs if (w.get('status') or '') == '已完成']
    wbs_end = max([_time(w.get('actual_end')) for w in wbs_done if w.get('actual_end')], default='')
    wbs_missing = [w for w in wbs if not w.get('actual_start') or not w.get('actual_end')]
    test_total = test.get('total') or len(cases)
    test_pass = test.get('passed') or 0
    test_fail = test.get('failed') or 0
    test_blocked = test.get('blocked') or 0
    report_ok = bool((test.get('raw_report') or {}).get('id'))
    round_row = test.get('round') or {}
    batch = test.get('batch') or {}
    review_status = release.get('release_review_status') or ''
    released_at = release.get('released_at') or ''
    is_closed = '关闭' in (order.get('status') or '')
    close_note = order.get('close_reason') or ''
    stages = [
        _stage(1, '需求提出', '登记问题、目标和验收口径', '已提出', _time(order.get('created_at') or order.get('raised_at')),
               order.get('created_by') or order.get('proposer') or '',
               _short(order.get('description'), 88) or '需求已登记。',
               [('产品', pname + '（%s）' % product if product else '—'), ('优先级', order.get('priority')),
                ('来源', order.get('source')), ('提出人', order.get('proposer') or order.get('created_by'))],
               [_chip('验收口径已登记', 'green') if order.get('acceptance') else _chip('验收口径待补', 'amber')],
               missing_note='需求登记时间或提出人未记录' if not (order.get('created_at') or order.get('raised_at')) else ''),
        _stage(2, '决定要做', '评审通过后进入方案和计划', '已通过' if order.get('review_result') in ('passed', '通过') else _v(order.get('review_result')),
               review_at, order.get('reviewed_by') or order.get('confirmer') or '',
               _v(order.get('review_note')) or '评审已记录。',
               [('评审结论', order.get('review_result')), ('方案等级', order.get('level')),
                ('方案负责人', order.get('scheme_owner')), ('评审意见', _short(order.get('review_note'), 66))],
               [_chip('评审已通过', 'green') if order.get('review_result') in ('passed', '通过') else _chip('评审结论待确认', 'amber')],
               missing_note='评审时间、评审人或评审结论未记录' if not review_at or not order.get('review_result') else ''),
        _stage(3, '方案制定与确认', '确定改什么、怎么改、边界在哪', '方案已锁定' if scheme_lock else '—',
               scheme_lock, scheme.get('locked_by') or order.get('scheme_owner') or '',
               _short(scheme.get('dev_plan'), 96) or '方案尚未锁定。',
               [('方案等级', scheme.get('level') or order.get('level')), ('决策人', scheme.get('decider') or order.get('reviewed_by')),
                ('变更范围', _short(scheme.get('change_scope'), 44)), ('锁定时间', scheme_lock)],
               [_chip('方案已锁定', 'green') if scheme_lock else _chip('方案未锁定', 'amber'),
                _chip('方案附件见工单')],
               missing_note='方案锁定时间或锁定人未记录' if not scheme_lock else ''),
        _stage(4, '测试方案制定与确认', '把验收口径拆成可执行用例', '测试方案已锁定' if plan_lock else '—',
               plan_lock, scheme.get('test_plan_locked_by') or order.get('test_plan_owner') or '',
               _short(scheme.get('test_plan_note'), 96) or ('需求用例 %d 条，覆盖正常、边界和异常场景。' % len(cases)),
               [('用例数', '%d 条' % len(cases)), ('测试方案', '%d 字' % len((scheme.get('test_plan_note') or '').strip())),
                ('测试负责人', order.get('test_plan_owner')),
                ('参与人', order.get('test_plan_participants')), ('锁定时间', plan_lock)],
               [_chip('测试方案已锁定', 'green') if plan_lock else _chip('测试方案未锁定', 'amber')],
               missing_note='测试方案锁定时间或锁定人未记录' if not plan_lock else ''),
        _stage(5, '纳入版本计划', '需求进入某个版本的交付范围', '已纳入' if version else '—',
               include_tl.get('created_at') or '', include_tl.get('operator') or '',
               '纳入 %s %s。' % (pname, version) if version else '尚未纳入版本。',
               [('版本', version), ('纳入时间', include_tl.get('created_at')),
                ('版本状态', release.get('status') or '—'), ('工单', order.get('no'))],
               [_chip('已纳入版本', 'green') if version else _chip('未纳入版本', 'amber')],
               missing_note='版本归属存在，但没有找到“纳入版本”动作日志' if version and not include_tl else ''),
        _stage(6, '制定计划并完成', 'WBS 任务实际开始、实际完成', '%d/%d 完成' % (len(wbs_done), len(wbs)) if wbs else '—',
               wbs_end, '、'.join(sorted({w.get('owner') or '' for w in wbs if w.get('owner')})) or '',
               '已展开 %d 个 WBS 任务；实际完成时间来自任务状态日志。' % len(wbs),
               [('WBS 任务', '%d 个' % len(wbs)), ('已完成', '%d 个' % len(wbs_done)),
                ('实际开始', wbs[0].get('actual_start') if wbs else '', 'missing' if not (wbs and wbs[0].get('actual_start')) else ''),
                ('实际完成', wbs_end)],
               [_chip('实际时间以日志为准', 'blue')] + ([_chip('实际时间齐全', 'green')] if not wbs_missing else []),
               table={'columns': ['WBS', '任务', '负责人', '状态', '计划', '实际'],
                      'rows': [[_v(w.get('wbs_code')), _v(w.get('name')), _v(w.get('owner')), _v(w.get('status')),
                                '%s → %s' % (_v(w.get('plan_start')), _v(w.get('plan_end'))),
                                '%s → %s' % (_v(w.get('actual_start')), _v(w.get('actual_end')))] for w in wbs]},
               missing_note=('%d 个任务缺实际开始或完成时间，普通视图显示“—”，不补造' % len(wbs_missing)) if wbs_missing else ''),
        _stage(7, '版本被测并推送', '按版本范围执行用例，原始报告归档', _v(round_row.get('conclusion') or batch.get('conclusion')),
               batch.get('completed_at') or round_row.get('completed_at') or '', batch.get('test_owner') or order.get('test_plan_owner') or '',
               '本轮 %d 条用例：%d 通过、%d 失败、%d 阻塞；批次结论为“%s”。' % (
                   test_total, test_pass, test_fail, test_blocked, _v(batch.get('conclusion'))),
               [('测试批次', batch.get('batch_no')), ('用例执行', '%d 条 · %d 通过 / %d 失败' % (test_total, test_pass, test_fail)),
                ('轮次结论', round_row.get('conclusion')), ('失败项', '%d 条' % test_fail if test_fail else '无'),
                ('测试报告', '部门测试原始报告' if report_ok else '', 'missing' if not report_ok else '')],
               [_chip('批次：%s' % _v(batch.get('conclusion')), 'red' if '不通过' in (batch.get('conclusion') or '') else 'amber'),
                _chip('轮次：%s' % _v(round_row.get('conclusion')), 'amber')] +
               ([_chip('缺陷 %d 条' % len(defects), 'red' if any((d.get('status') or '') not in ('已修复', '已关闭', '已验证') for d in defects) else 'green')] if defects else []) +
               ([_chip('原始报告已归档', 'blue')] if report_ok else []),
               [_action('查看测试任务详情', 'task', 'primary'), _action('查看用例执行', 'exec'), _action('查看原始报告', 'report')],
               missing_note='需求已纳入版本，但没有找到关联的测试批次' if not batch else '',
               table={'columns': ['批次', '用例执行', '结论'], 'rows': [[_v(batch.get('batch_no')),
                       '%d 条 · %d 通过 / %d 失败' % (test_total, test_pass, test_fail), _v(round_row.get('conclusion'))]] if batch else []},
               tables=[t for t in [_defect_stage_table(defects)] if t]),
        _stage(8, '版本评审可发布', '发布评审通过后自动关闭需求', '已关闭' if is_closed else (review_status or '—'),
               released_at or _time(order.get('accept_at')), release.get('release_review_by') or order.get('accept_by') or '',
               ('发布评审通过，需求随版本发布自动关闭。' if is_closed else
                ('发布评审已通过；等待需求验收与关闭。' if review_status == '已通过' else
                 ('发布评审已驳回，等待整改后重新提交。' if review_status == '驳回' else
                  ('发布评审进行中。' if review_status == '待评审' else '等待版本发布评审。')))),
               [('发布结论', review_status or '—'), ('评审人', release.get('release_review_by')),
                ('评审时间', release.get('release_review_at')), ('关闭来源', order.get('close_source'))],
               [_chip('版本发布后自动关闭', 'green') if is_closed else
                (_chip('评审已通过，待验收关闭', 'amber') if review_status == '已通过' else
                 (_chip('评审已驳回', 'red') if review_status == '驳回' else _chip('尚未发布', 'amber')))],
               missing_note='需求已关闭，但找不到发布评审或关闭来源' if is_closed and not review_status else ''),
    ]
    # 计划外需求：不排版本、直接进 WBS 交付，做完回需求工单结项。
    # 这条线上不该出现“未纳入版本”“等发布评审”的缺口提示，否则履历看着像没走完。
    close_source = (order.get('close_source') or '').strip()
    close_type = (order.get('close_type') or '').strip()
    wbs_all_done = bool(wbs) and all((w.get('status') or '').strip() in ('已完成', '已取消') for w in wbs)
    wbs_close = bool(wbs) and not version and (
        close_source == 'wbs_done' or (close_type == 'done' and is_closed) or wbs_all_done)
    close_tl = next((x for x in reversed(timeline) if '结项' in (x.get('action') or '')), {})
    if wbs_close:
        stages[4] = _stage(
            5, '是否纳入版本规划', '确认不进版本，改为计划外直接交付', '不纳入版本',
            '', order.get('reviewed_by') or order.get('confirmer') or '',
            '评审结论为要做，但经确认不排版本；转由 WBS 直接交付，做完在需求工单结项。',
            [('版本', '未纳入（计划外）'), ('WBS 任务', '%d 个' % len(wbs)),
             ('关闭来源', '纳入WBS完成·未进版本' if is_closed else '待结项'),
             ('工单', order.get('no'))],
            [_chip('计划外·不进版本', 'blue'), _chip('WBS 直接交付', 'green'),
             _chip('不需要版本发布评审', 'muted')])
        if not batch:
            stages[6] = _stage(
                7, '按需求用例验收', '未进版本，没有版本测试批次可跑', '不适用（计划外）',
                wbs_end, '、'.join(sorted({w.get('owner') or '' for w in wbs if w.get('owner')})) or '',
                '这条需求没进版本，因此没有部门测试批次；验收依据为 WBS 交付物与需求用例（%d 条）。' % len(cases),
                [('需求用例', '%d 条' % len(cases)), ('测试批次', '无（计划外需求）'),
                 ('WBS 实际完成', wbs_end)],
                [_chip('无版本批次属正常', 'muted'), _chip('以交付物和用例为准', 'blue')],
                missing_note='' if wbs_end != '缺失' else 'WBS 实际完成时间缺失，未补造')
        if is_closed:
            stages[7] = _stage(
                8, '需求结项', '交付完成后由需求负责人在需求工单结项', '已关闭',
                _time(close_tl.get('created_at')) or _time(order.get('updated_at')), close_tl.get('operator') or '',
                '结项方式：完成（纳入 WBS，未进版本）。' + (('说明：' + (order.get('close_reason') or '')) if order.get('close_reason') else ''),
                [('结项类型', '完成结项'), ('关闭来源', '纳入WBS完成·未进版本'),
                 ('结项人', close_tl.get('operator')), ('结项时间', _time(close_tl.get('created_at'))),
                 ('版本', '未纳入')],
                [_chip('已完成并结项', 'green')],
                missing_note='需求已结项，但没有找到结项记录' if not close_tl else '')
        else:
            stages[7] = _stage(
                8, '需求结项', 'WBS 已交付，等需求负责人结项', '待结项',
                wbs_end, '', 'WBS 任务已全部完成，还差一步：回到需求工单点「关闭需求」做结项，履历才闭环。',
                [('结项类型', '待选择'), ('关闭来源', '—'), ('版本', '未纳入')],
                [_chip('待需求负责人结项', 'amber')])

    happened = [
        bool(_time(order.get('created_at') or order.get('raised_at'))),
        bool(review_at and order.get('review_result')),
        bool(scheme_lock),
        bool(plan_lock),
        bool(version) or (wbs_close and bool(wbs)),
        bool(wbs),
        bool(batch) or wbs_close,
        bool(is_closed or review_status in ('已通过', '驳回')),
    ]
    for stage, ok in zip(stages, happened):
        stage['happened'] = ok
    missing = [s['missing_note'] for s in stages if s.get('missing_note')]
    node_done = sum(1 for s in stages if s.get('happened'))
    node_total = len(stages)
    return {
        'kind': 'demand', 'key': 'demand:%s' % no, 'title': '%s 需求履历' % no,
        'subtitle': order.get('title') or '',
        'eyebrow': 'DEMAND TRACE', 'status_label': order.get('status') or '需求',
        'status_tone': _tone(order.get('status')),
        'meta': [('产品', pname + '（%s）' % product if product else '—'), ('提出人', order.get('proposer') or order.get('created_by')),
                 ('优先级', order.get('priority')), ('当前状态', order.get('status')),
                 ('方案等级', order.get('level')), ('方案负责人', order.get('scheme_owner')),
                 ('测试负责人', order.get('test_plan_owner')), ('版本', version or '—')],
        'metrics': [
            {'label': '需求节点', 'value': '%d / %d' % (node_done, node_total),
             'note': ('从提出到关闭' if node_done == node_total
                      else ('尚未开始' if node_done == 0 else '还有 %d 个节点未留痕' % (node_total - node_done))),
             'tone': 'green' if node_done == node_total else ('blue' if node_done else 'muted')},
            {'label': '方案', 'value': '1 版', 'note': '方案锁定' if scheme_lock else '方案待锁定', 'tone': 'green' if scheme_lock else 'amber'},
            {'label': '需求用例', 'value': '%d 条' % len(cases), 'note': '正常 / 边界 / 异常', 'tone': 'blue'},
            {'label': '测试结论', 'value': _v(round_row.get('conclusion') or batch.get('conclusion')),
             'note': '批次：%s' % _v(batch.get('conclusion')), 'tone': 'amber' if test_fail else 'green'},
        ],
        'stages': stages, 'matrix': [], 'missing': missing if admin else [], 'admin': admin,
        'product_code': product, 'version_no': version, 'demand_no': no,
        'frozen': False, 'snapshot_no': '', 'source': 'live', 'generated_at': now(),
        'archive': {'bundle': _final_bundle(product, version).get('bundle_no') if version else '',
                    'count': _bundle_count(_final_bundle(product, version)) if version else 0,
                    'status': '完整' if version and _final_bundle(product, version) else '未生成'},
        'integrity': _integrity_badge(file_ids=[r['file_id'] for r in _rows(
            'data/file_center.db', 'SELECT file_id FROM fc_links WHERE business_no=?', (no,))],
            trace_ids=[r['id'] for r in _rows(
                'data/file_center.db', "SELECT id FROM fc_traces WHERE kind='demand' AND demand_no=?", (no,))]),
        'demand_links': ([{'title': '所属版本 %s' % version,
                           'href': '/file_center/traces/version/%s/%s' % (product, version)}] if version and product else []),
        'order_id': order.get('id') or 0,
    }


def trace_action_urls(data, base_url=''):
    """给阶段的动作补上真实路由；base_url 用于单页导出时保留可点击地址。"""
    product = data.get('product_code') or ''
    version = data.get('version_no') or ''
    no = data.get('demand_no') or ''
    if data.get('kind') == 'demand':
        test = _demand_test(_one(DEMAND_DB, 'SELECT * FROM demand_order_orders WHERE no=?', (no,)))
        if not (test.get('batch') or test.get('campaign')):
            test = _test_context(product, version) if version else {}
    else:
        test = _test_context(product, version) if version else {}
    batch = test.get('batch') or {}
    campaign = test.get('campaign') or {}
    cid = campaign.get('id') or 0
    rid = test.get('round', {}).get('id') or batch.get('round_id') or 0
    bid = batch.get('id') or 0
    base = (base_url or '').rstrip('/')
    bundle_id = (data.get('archive') or {}).get('id') or 0
    if not bundle_id and version:
        bundle_row = _final_bundle(product, version)
        bundle_id = bundle_row.get('id') or 0
        # 老快照没有存 bundle id；只在导航层补出精确资料包地址，不改动快照正文。
        if bundle_id:
            data.setdefault('archive', {})['id'] = bundle_id
    urls = {
        'task': '%s/dept_testing/tasks/%s?tab=exec' % (base, cid) if cid else '',
        'exec': '%s/dept_testing/tasks/%s?tab=exec&round=%s' % (base, cid, rid) if cid else '',
        'transfer': '%s/dept_testing/tasks/%s?tab=transfer' % (base, cid) if cid else '',
        'batch': '%s/dept_testing/batch/%s' % (base, bid) if bid else '',
        'report': '%s/dept_testing/tasks/%s?tab=report&round=%s' % (base, cid, rid) if cid else '',
        'bundle': ('%s/file_center/bundles/%s' % (base, bundle_id)) if bundle_id else
                  ('%s/file_center/bundles' % base if base else '/file_center/bundles'),
        'release_review': ('%s/version_plan/versions/%s?product=%s#release-review' % (base, version, product))
                          if version else '',
    }
    for stage in data.get('stages') or []:
        for action in stage.get('actions') or []:
            action['href'] = urls.get(action.get('target')) or ''
    for d in data.get('demand_links') or []:
        if d.get('no'):
            d['href'] = '%s/file_center/traces/demand/%s' % (base, d['no'])
    return data


def _snapshot_no(kind, product, version, no):
    prefix = 'TR-V' if kind == 'version' else 'TR-D'
    tail = datetime.now().strftime('%Y%m%d%H%M%S') + secrets.token_hex(2)
    if kind == 'version':
        return '%s-%s-%s-%s' % (prefix, re.sub(r'[^A-Za-z0-9]+', '', product)[:12] or 'P',
                                re.sub(r'[^A-Za-z0-9.]+', '', version)[:16] or 'V', tail)
    return '%s-%s-%s' % (prefix, re.sub(r'[^A-Za-z0-9]+', '', no)[:20] or 'D', tail)


def _trace_css():
    path = os.path.join(os.path.dirname(__file__), 'static', 'fc_trace.css')
    try:
        with open(path, encoding='utf-8') as f:
            return f.read()
    except Exception:
        return ''


def render_standalone(data, base_url=''):
    # 独立 HTML 不经过 Flask 模板上下文，避免后台任务/无请求场景拿不到 session。
    from jinja2 import Environment, FileSystemLoader, select_autoescape
    if base_url:
        trace_action_urls(data, base_url=base_url.rstrip('/'))
    env = Environment(loader=FileSystemLoader(os.path.join(os.path.dirname(__file__), 'templates')),
                      autoescape=select_autoescape(['html', 'xml']), trim_blocks=True, lstrip_blocks=True)
    tpl = env.get_template('fc_trace_doc.html')
    return tpl.render(standalone=True, css=_trace_css(), data=data, export_url='', print_url='')


def absolutize_links(body, base_url):
    """导出给用户的 HTML 在内网打开时，把站内根路径改成当前服务地址。"""
    base = (base_url or '').rstrip('/')
    if not base:
        return body
    return re.sub(r'(href|src)="/(?!/)', lambda m: '%s="%s/' % (m.group(1), base), body)


def _write_snapshot(kind, data, source='release', actor='system'):
    ensure_schema()
    product = data.get('product_code') or ''
    version = data.get('version_no') or ''
    no = data.get('demand_no') or ''
    trace_key = 'version:%s:%s' % (product, version) if kind == 'version' else 'demand:%s' % no
    trace_no = _snapshot_no(kind, product, version, no)
    body = render_standalone(dict(data, frozen=True, snapshot_no=trace_no, source=source,
                                  frozen_at=now(), admin=False))
    folder = os.path.join(TRACE_DIR, _clean(product, 32) or 'P', _clean(version, 32) or 'V')
    os.makedirs(abspath(folder), exist_ok=True)
    filename = trace_no + '.html'
    path = os.path.join(folder, filename)
    with open(abspath(path), 'w', encoding='utf-8') as f:
        f.write(body)
    digest = hashlib.sha256(body.encode('utf-8')).hexdigest()
    snapshot_json = safe_json({k: v for k, v in dict(data, frozen=True, snapshot_no=trace_no,
                                                     source=source, frozen_at=now(), admin=False).items()
                               if k not in ('admin', 'missing')})
    con = sqlite3.connect(abspath('data/file_center.db'), timeout=20)
    try:
        con.execute('''INSERT INTO fc_traces(trace_key,trace_no,kind,product_code,version_no,demand_no,order_id,
                        source,snapshot_json,html_path,sha256,generated_at,frozen_at,created_by,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(trace_key) DO UPDATE SET trace_no=excluded.trace_no,source=excluded.source,
                        snapshot_json=excluded.snapshot_json,html_path=excluded.html_path,sha256=excluded.sha256,
                        generated_at=excluded.generated_at,frozen_at=excluded.frozen_at,created_by=excluded.created_by,
                        updated_at=excluded.updated_at''',
                    (trace_key, trace_no, kind, product, version, no, int(data.get('order_id') or 0),
                     source, snapshot_json, path, digest, data.get('generated_at') or now(), now(), actor, now(), now()))
        con.commit()
    finally:
        con.close()
    return {'trace_no': trace_no, 'html_path': path, 'sha256': digest, 'frozen_at': now(), 'source': source,
            'product_code': product, 'version_no': version, 'demand_no': no}


def freeze_version(product, version, actor='system', source='release', admin=False, archive=None):
    data = build_version(product, version, admin=admin, archive=archive)
    if not data:
        raise ValueError('版本不存在：%s %s' % (product, version))
    trace_action_urls(data)
    data['generated_at'] = now()
    return _write_snapshot('version', data, source=source, actor=actor)


def freeze_demand(no, actor='system', source='release', admin=False):
    data = build_demand(no, admin=admin)
    if not data:
        raise ValueError('需求不存在：%s' % no)
    trace_action_urls(data)
    data['generated_at'] = now()
    info = _write_snapshot('demand', data, source=source, actor=actor)
    # 冻结需求履历时把它引用的证据一起核验：履历头部的结论当场就成立，不留“未核验”
    try:
        from . import integrity as integrity_mod
        fids = [r['file_id'] for r in _rows('data/file_center.db',
                                            'SELECT file_id FROM fc_links WHERE business_no=?', (no,))]
        integrity_mod.run_integrity(actor=actor, file_ids=[x for x in fids if x], bundle_ids=[],
                                    trace_ids=[r['id'] for r in _rows(
                                        'data/file_center.db',
                                        "SELECT id FROM fc_traces WHERE kind='demand' AND demand_no=?", (no,))])
    except Exception:
        pass
    return info


def freeze_version_bundle(product, version, actor='system', source='release', archive=None,
                          demand_nos=None):
    vinfo = freeze_version(product, version, actor=actor, source=source, archive=archive)
    if demand_nos is None:
        demands = _rows(DEMAND_DB, "SELECT no FROM demand_order_orders WHERE version_no=? AND "
                                   "(COALESCE(version_product,'')=? OR COALESCE(version_product,'')='') ORDER BY id",
                        (version, product))
        demand_nos = [row.get('no') for row in demands]
    out = [vinfo]
    for no in demand_nos:
        if no:
            out.append(freeze_demand(no, actor=actor, source=source))
    return out


def get_frozen(kind, product='', version='', no='', admin=False):
    key = 'version:%s:%s' % (product, version) if kind == 'version' else 'demand:%s' % no
    row = _one('data/file_center.db', 'SELECT * FROM fc_traces WHERE trace_key=? ORDER BY id DESC', (key,))
    if not row:
        return None, {}
    try:
        data = json.loads(row.get('snapshot_json') or '{}')
    except Exception:
        data = {}
    data['frozen'] = True
    data['snapshot_no'] = row.get('trace_no') or ''
    data['source'] = row.get('source') or 'release'
    data['frozen_at'] = row.get('frozen_at') or ''
    data['html_path'] = row.get('html_path') or ''
    data['sha256'] = row.get('sha256') or ''
    data['admin'] = bool(admin)
    # 快照 JSON 保留每个阶段的 missing_note，但普通视图始终不展示；
    # 管理员打开已发布版本时，看到的是同一份冻结数据 + 缺失提示，而不是发布后的活数据。
    data['missing'] = [s.get('missing_note') for s in (data.get('stages') or []) if s.get('missing_note')] if admin else []
    trace_action_urls(data)
    return data, row


def _refresh_integrity(data):
    """履历可能是冻结快照，但“证据还在不在”要按当前状态重新算，不能沿用冻结时的结论。"""
    if not data:
        return data
    try:
        if data.get('kind') == 'version':
            product, version = data.get('product_code') or '', data.get('version_no') or ''
            data['integrity'] = _integrity_badge(
                file_ids=[r['file_id'] for r in _rows(
                    'data/file_center.db', 'SELECT i.file_id FROM fc_bundle_items i JOIN fc_bundles b ON b.id=i.bundle_id '
                                           'WHERE b.product_code=? AND b.version_no=?', (product, version))],
                bundle_ids=[r['id'] for r in _rows(
                    'data/file_center.db', 'SELECT id FROM fc_bundles WHERE product_code=? AND version_no=?',
                    (product, version))],
                trace_ids=[r['id'] for r in _rows(
                    'data/file_center.db', "SELECT id FROM fc_traces WHERE kind='version' "
                                           'AND product_code=? AND version_no=?', (product, version))])
        else:
            no = data.get('demand_no') or ''
            data['integrity'] = _integrity_badge(
                file_ids=[r['file_id'] for r in _rows(
                    'data/file_center.db', 'SELECT file_id FROM fc_links WHERE business_no=?', (no,))],
                trace_ids=[r['id'] for r in _rows(
                    'data/file_center.db', "SELECT id FROM fc_traces WHERE kind='demand' AND demand_no=?", (no,))])
    except Exception:
        pass
    return data


def resolve_version_trace(product, version, admin=False, audit=False):
    data, row = get_frozen('version', product, version, admin=admin)
    if data and not audit:
        return _refresh_integrity(data), row
    live = build_version(product, version, admin=admin)
    if not live:
        return None, {}
    v = _version(product, version)
    if data and audit:
        return live, row
    if v and (v.get('status') in ('已发布', '已归档') or v.get('release_review_status') == '已通过'):
        info = freeze_version(product, version, actor='system', source='post', admin=False)
        data2, row2 = get_frozen('version', product, version)
        data2['source'] = 'post'
        data2['snapshot_no'] = info['trace_no']
        data2['frozen_at'] = info['frozen_at']
        return _refresh_integrity(data2), row2
    trace_action_urls(live)
    return live, {}


def resolve_demand_trace(no, admin=False, audit=False):
    data, row = get_frozen('demand', no=no, admin=admin)
    if data and not audit:
        return _refresh_integrity(data), row
    live = build_demand(no, admin=admin)
    if not live:
        return None, {}
    order = _one(DEMAND_DB, 'SELECT * FROM demand_order_orders WHERE no=?', (no,))
    release = _demand_release(order)
    if data and audit:
        return live, row
    if release and (release.get('status') in ('已发布', '已归档') or release.get('release_review_status') == '已通过'):
        info = freeze_demand(no, actor='system', source='post', admin=False)
        data2, row2 = get_frozen('demand', no=no)
        data2['source'] = 'post'
        data2['snapshot_no'] = info['trace_no']
        data2['frozen_at'] = info['frozen_at']
        return _refresh_integrity(data2), row2
    trace_action_urls(live)
    return live, {}


def _clean(value, limit=40):
    value = re.sub(r'[\\/:*?"<>|\s]+', '-', str(value or '')).strip('-')
    return value[:limit] or 'untitled'


def render_demand_doc(no, kind='scheme'):
    order = _one(DEMAND_DB, 'SELECT * FROM demand_order_orders WHERE no=?', (no,))
    if not order:
        return ''
    return scheme_document(order, _demand_scheme(order), kind)


def scheme_document(order, scheme, kind='scheme'):
    """生成 08 方案/测试方案单页；只取需求工单里的当前方案，不复制数据库。"""
    title = '方案' if kind == 'scheme' else '测试方案'
    rows = []
    if kind == 'scheme':
        rows = [('方案等级', scheme.get('level') or order.get('level') or ''),
                ('决策人', scheme.get('decider') or order.get('reviewed_by') or ''),
                ('方案负责人', order.get('scheme_owner') or ''),
                ('锁定时间', scheme.get('locked_at') or ''),
                ('研发方案', scheme.get('dev_plan') or ''),
                ('变更范围', scheme.get('change_scope') or ''),
                ('自测要点', scheme.get('self_test_points') or '')]
    else:
        cases = _demand_cases(order)
        rows = [('测试负责人', order.get('test_plan_owner') or ''),
                ('参与人', order.get('test_plan_participants') or ''),
                ('锁定时间', scheme.get('test_plan_locked_at') or ''),
                ('测试范围', scheme.get('test_scope') or order.get('acceptance') or ''),
                ('测试方案说明', scheme.get('qa_test_points') or scheme.get('test_plan_note') or ''),
                ('用例数', '%d 条' % len(cases))]
    body = ''.join('<tr><th>%s</th><td>%s</td></tr>' % (html.escape(str(k)), html.escape(str(v)).replace('\n', '<br>'))
                   for k, v in rows)
    cases_html = ''
    if kind != 'scheme':
        cases = _demand_cases(order)
        cases_html = '<h2>需求用例</h2><table><thead><tr><th>编号</th><th>用例</th><th>类型</th><th>预期</th></tr></thead><tbody>' + ''.join(
            '<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>' % (
                html.escape(c.get('code') or ''), html.escape(c.get('title') or ''),
                html.escape(c.get('case_type') or ''), html.escape(c.get('expected') or '').replace('\n', '<br>'))
            for c in cases) + '</tbody></table>'
    return '''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>%s · %s</title>
<style>body{margin:0;background:#f5f7fb;color:#1c2736;font-family:-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}main{max-width:820px;margin:24px auto;background:#fff;border:1px solid #e4eaf3;border-radius:12px;padding:28px 34px}h1{font-size:22px;margin:0 0 4px}p{color:#65758a;font-size:13px}table{width:100%%;border-collapse:collapse;margin:14px 0 22px}th,td{border:1px solid #e4eaf3;padding:8px 10px;text-align:left;font-size:13px;vertical-align:top}th{background:#f8faff;width:120px;color:#40516a}h2{font-size:15px;border-left:3px solid #2563eb;padding-left:9px;margin-top:24px}</style>
</head><body><main><h1>%s · %s</h1><p>%s　%s　%s</p><table>%s</table>%s</main></body></html>''' % (
        html.escape(order.get('no') or ''), html.escape(title), html.escape(order.get('no') or ''),
        html.escape(title), html.escape(order.get('title') or ''), html.escape(order.get('product_code') or ''),
        html.escape(order.get('version_no') or ''), body, cases_html)
