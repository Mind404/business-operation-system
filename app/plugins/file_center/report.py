# -*- coding: utf-8 -*-
"""版本测试报告：只读汇总 version_plan / dept_testing / WBS / 需求工单。

报告是“版本级汇总”，不替代部门测试原始报告；原始报告作为证据列在清单里。
"""
import html
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from flask import current_app, has_request_context, render_template

from . import docx_builder
from .db import abspath, app_root, rel
from .sources import _ro, _rows, _wbs_closure, _wbs_status_logs

VERSION_DB = 'data/version_plan.db'
DEPT_DB = 'data/dept_testing.db'
DEMAND_DB = 'data/demand_order.db'
MAIN_DB = 'business.db'


def _safe_rows(con, sql, args=()):
    try:
        return _rows(con.execute(sql, args))
    except Exception:
        return []


def _one(con, sql, args=()):
    try:
        row = con.execute(sql, args).fetchone()
        return dict(row) if row else {}
    except Exception:
        return {}


def _date(s):
    return (s or '')[:10]


def _closed_status(status):
    s = status or ''
    if any(x in s for x in ('未关闭', '待关闭', '关闭中')):
        return False
    return any(x in s for x in ('已关闭', '已完成', '已验收', '已验证', '已发布', '验收通过'))


def _defect_closed(status):
    """v17.11.4.0：与部门测试同一口径——只有「已关闭」算关闭，待验证仍算未关闭。

    历史数据里可能有「关闭 / 已验证」这类旧写法，继续认。
    """
    s = (status or '').strip()
    if any(x in s for x in ('未关闭', '待关闭', '关闭中')):
        return False
    try:
        from status_rules import defect_closed
    except ImportError:
        from app.status_rules import defect_closed
    return defect_closed(s) or s in ('关闭', '已验证')


def _product_name(code):
    try:
        con = _ro(VERSION_DB)
        row = con.execute('SELECT name FROM version_plan_products WHERE code=?', (code or '',)).fetchone()
        con.close()
        return row['name'] if row else (code or '')
    except Exception:
        return code or ''


def _version_row(product, version):
    con = _ro(VERSION_DB)
    try:
        row = _one(con, 'SELECT * FROM version_plan_versions WHERE product_code=? AND version_no=?',
                   (product or '', version or ''))
        release = _one(con, 'SELECT * FROM version_plan_releases WHERE product_code=? AND version_no=?',
                       (product or '', version or ''))
        checks = _safe_rows(con, 'SELECT * FROM version_plan_release_checks WHERE product_code=? AND version_no=? ORDER BY item_no',
                            (product or '', version or ''))
        signs = _safe_rows(con, 'SELECT * FROM version_plan_release_signoffs WHERE product_code=? AND version_no=? ORDER BY id',
                           (product or '', version or ''))
        # 历史版本没有单独写检查项/签核表时，用版本表里的发布评审字段还原一条记录。
        # 这不是补造：评审时间、评审人、结论和意见都来自实际评审动作。
        if not checks and row and (row.get('release_review_at') or row.get('release_review_status') in ('已通过', '已驳回')):
            checks = [{
                'item_no': 1, 'label': '发布评审', 'result': row.get('release_review_status') or '',
                'evidence': row.get('release_type') or '', 'checked_by': row.get('release_review_by') or '',
                'checked_at': row.get('release_review_at') or '',
            }]
        if not signs and row and (row.get('release_review_at') or row.get('release_review_status') in ('已通过', '已驳回')):
            signs = [{
                'role': '产品负责人', 'reviewer': row.get('release_review_by') or '',
                'verdict': row.get('release_review_status') or '',
                'comment': row.get('release_review_note') or '', 'signed_at': row.get('release_review_at') or '',
            }]
        return row, release, checks, signs
    finally:
        con.close()


def _demands(product, version):
    if not os.path.isfile(rel(DEMAND_DB)):
        return []
    con = _ro(DEMAND_DB)
    try:
        sql = ('SELECT * FROM demand_order_orders WHERE version_no=? '
               'AND (version_product=? OR COALESCE(version_product,\'\')=\'\') ORDER BY id')
        rows = _safe_rows(con, sql, (version or '', product or ''))
        return rows
    finally:
        con.close()


def _batches(product, version):
    if not os.path.isfile(rel(DEPT_DB)):
        return []
    con = _ro(DEPT_DB)
    try:
        rows = _safe_rows(con, 'SELECT * FROM dt_batches WHERE product_code=? AND version_no=? ORDER BY id DESC',
                          (product or '', version or ''))
        # 归档批次带 #，只作为历史，不当作本次版本测试主批次
        return [r for r in rows if '#' not in (r.get('batch_no') or '')]
    finally:
        con.close()


def _test_context(product, version):
    if not os.path.isfile(rel(DEPT_DB)):
        return {}
    con = _ro(DEPT_DB)
    try:
        batches = _batches(product, version)
        if not batches:
            return {'batches': [], 'campaigns': [], 'rounds': [], 'exec': [], 'defects': [], 'artifacts': [], 'reports': []}
        # 优先取已完成的批次，其次取最新批次
        done = [b for b in batches if (b.get('status') or '') == '测试完成']
        batch = (done or batches)[0]
        cid = batch.get('campaign_id')
        rid = batch.get('round_id')
        campaigns = _safe_rows(con, 'SELECT * FROM qt_campaigns WHERE id=?', (cid,))
        rounds = _safe_rows(con, 'SELECT * FROM qt_rounds WHERE id=?', (rid,))
        execs = _safe_rows(con, 'SELECT result,COUNT(*) n FROM qt_executions WHERE round_id=? GROUP BY result', (rid,))
        defects = _safe_rows(con, 'SELECT * FROM qt_defects WHERE round_id=? ORDER BY id', (rid,))
        if not defects:
            # 仅在轮次没有缺陷时，补该测试任务下未挂轮次的历史缺陷；
            # 不能把同任务其他轮次的缺陷算进本版本。
            defects = _safe_rows(con, 'SELECT * FROM qt_defects WHERE campaign_id=? '
                                      'AND (round_id=0 OR round_id IS NULL) ORDER BY id', (cid,))
        arts = _safe_rows(con, 'SELECT * FROM qt_artifacts WHERE campaign_id=? AND (round_id=? OR round_id=0) ORDER BY id',
                          (cid, rid))
        reports = _safe_rows(con, 'SELECT * FROM qt_reports WHERE round_id=? ORDER BY id DESC', (rid,))
        return {'batch': batch, 'batches': batches, 'campaign': campaigns[0] if campaigns else {},
                'round': rounds[0] if rounds else {}, 'exec': execs, 'defects': defects,
                'artifacts': arts, 'reports': reports}
    finally:
        con.close()


def _wbs_tasks(product, version):
    if not os.path.isfile(rel(MAIN_DB)):
        return []
    con = _ro(MAIN_DB)
    try:
        # 任务级 version_no 是首选；老项目只写了项目级版本归属，按项目兜底，
        # 否则一键展开后资料中心会报“未找到该版本的 WBS 交付任务”。
        rows = _safe_rows(con, "SELECT * FROM wbs_tasks WHERE "
                               "(version_no=? AND (version_product=? OR COALESCE(version_product,'')='')) "
                               "OR project_id IN (SELECT id FROM wbs_projects WHERE version_no=? "
                               "AND COALESCE(version_product,'')=?) ORDER BY id",
                          (version or '', product or '', version or '', product or ''))
        logs = _wbs_status_logs(con)
        out = []
        for t in rows:
            h = _wbs_closure(t, logs.get(t.get('id'), []))
            out.append({'id': t.get('id'), 'name': t.get('name') or '', 'wbs_code': t.get('wbs_code') or '',
                        'status': t.get('status') or '', 'owner': t.get('owner') or '缺失', 'participants': t.get('participants') or t.get('collaborators') or '缺失',
                        'plan_start': _date(t.get('plan_start')) or '缺失',
                        'plan_end': _date(t.get('plan_end')) or '缺失',
                        **h})
        return out
    finally:
        con.close()


def _artifact_name(art):
    return art.get('file_name') or art.get('stored_name') or ''


def _package_of(test):
    arts = test.get('artifacts') or []
    prim = [a for a in arts if a.get('is_primary')]
    if prim:
        return prim[0]
    packs = [a for a in arts if '版本包' in (a.get('category') or '') or '发布' in (a.get('category') or '')]
    return packs[0] if packs else {}


def build_data(product, version, phase='review'):
    v, release, checks, signs = _version_row(product, version)
    if not v:
        raise ValueError('版本不存在：%s %s' % (product, version))
    test = _test_context(product, version)
    batch = test.get('batch') or {}
    campaign = test.get('campaign') or {}
    rnd = test.get('round') or {}
    demands = _demands(product, version)
    wbs = _wbs_tasks(product, version)
    package = _package_of(test)

    execs = {r.get('result'): int(r.get('n') or 0) for r in (test.get('exec') or [])}
    ex_total = sum(execs.values())
    total = max(int(batch.get('total') or 0), ex_total)
    passed = max(int(batch.get('passed') or 0), execs.get('pass', 0))
    failed = max(int(batch.get('failed') or 0), execs.get('fail', 0))
    blocked = max(int(batch.get('blocked') or 0), execs.get('blocked', 0))
    if total < passed + failed + blocked:
        total = passed + failed + blocked
    notrun = max(total - passed - failed - blocked, 0)
    rate = ('%.1f%%' % (passed * 100.0 / total)) if total else '—'

    dclosed = sum(1 for d in demands if _closed_status(d.get('status')))
    defect_total = len(test.get('defects') or [])
    defect_closed = sum(1 for d in (test.get('defects') or []) if _defect_closed(d.get('status')))
    by_status = {}
    for d in (test.get('defects') or []):
        s = d.get('status') or '未填'
        by_status[s] = by_status.get(s, 0) + 1
    open_defects = [d for d in (test.get('defects') or []) if not _defect_closed(d.get('status'))]

    risks = []
    for line in (v.get('known_issues') or '').splitlines():
        if line.strip():
            risks.append(line.strip())
    for d in open_defects:
        risks.append('未关闭缺陷 %s（%s，%s）：%s' % (d.get('bug_no') or d.get('id'), d.get('severity') or '未定级',
                                                d.get('status') or '未填', (d.get('description') or '')[:80]))
    if rnd.get('waiver_note'):
        risks.append('测试豁免/遗留说明：%s' % rnd.get('waiver_note'))
    if batch.get('conclusion'):
        risks.append('测试结论：%s' % batch.get('conclusion'))
    if not package:
        risks.append('未找到版本包：发布资料包将标记“不完整”。')

    evidence = []
    for r in (test.get('reports') or []):
        evidence.append({'name': r.get('title') or '部门测试报告', 'type': '测试报告',
                         'url': '/dept_testing/reports/%s/file' % r.get('id'), 'note': '部门测试原始报告'})
    for a in (test.get('artifacts') or []):
        evidence.append({'name': _artifact_name(a), 'type': a.get('category') or '测试产物',
                         'url': '/dept_testing/artifacts/%s/download' % a.get('id'),
                         'note': '主包' if a.get('is_primary') else ''})
    if package:
        evidence.insert(0, {'name': _artifact_name(package), 'type': '版本文件',
                            'url': '/dept_testing/artifacts/%s/download' % package.get('id'),
                            'note': '发布评审/发布资料包的版本文件'})

    report = {
        'report_no': 'VTR-%s-%s-%s' % (product or '', version or '', datetime.now().strftime('%Y%m%d')),
        'title': '%s %s 版本测试报告' % (product or '', version or ''),
        'product_code': product, 'product_name': _product_name(product), 'version_no': version,
        'vtype': v.get('vtype') or '', 'phase': phase,
        'version_status': v.get('status') or '', 'release_status': release.get('status') or '',
        'review_status': v.get('release_review_status') or '未提交',
        'review_submitted_by': v.get('release_review_submitted_by') or '',
        'review_submitted_at': v.get('release_review_submitted_at') or '',
        'review_submit_note': v.get('release_review_submit_note') or '',
        'review_by': v.get('release_review_by') or '',
        'review_at': v.get('release_review_at') or '',
        'review_note': v.get('release_review_note') or '',
        'released_at': v.get('released_at') or '',
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'scope': {
            'freeze_date': _date(v.get('freeze_date')), 'test_date': _date(v.get('test_date')),
            'release_date': _date(v.get('release_date')), 'modules': v.get('modules') or '未填写',
            'interface_change': v.get('interface_change') or '未填写',
            'regression_scope': v.get('regression_scope') or '未填写',
            'target_customers': v.get('target_customers') or '未填写',
            'upgrade_path': v.get('upgrade_path') or '未填写',
            'rollback_plan': v.get('rollback_plan') or release.get('rollback_plan') or '未填写',
            'release_type': v.get('release_type') or '',
        },
        'release_note': release.get('content') or '',
        'release_note_html': html.escape(release.get('content') or '').replace('\n', '<br>'),
        'demands': demands,
        'demand_stats': {'total': len(demands), 'closed': dclosed, 'open': len(demands) - dclosed},
        'test': {
            'batch_no': batch.get('batch_no') or '', 'batch_status': batch.get('status') or '',
            'campaign': campaign.get('name') or '', 'round': rnd.get('name') or rnd.get('round_no') or '',
            'round_conclusion': rnd.get('conclusion') or batch.get('conclusion') or '',
            'test_owner': batch.get('test_owner') or campaign.get('owner') or '',
            'start': _date(rnd.get('start_date')) or _date(batch.get('created_at')),
            'end': _date(rnd.get('end_date')) or _date(batch.get('completed_at')),
            'completed_at': batch.get('completed_at') or '',
            'total': total, 'passed': passed, 'failed': failed, 'blocked': blocked, 'notrun': notrun,
            'pass_rate': rate, 'conclusion': batch.get('conclusion') or rnd.get('conclusion') or '',
            'open_defects_at_complete': rnd.get('open_defects_at_complete'),
            'waiver_note': rnd.get('waiver_note') or '',
        },
        'defects': test.get('defects') or [],
        'defect_stats': {'total': defect_total, 'closed': defect_closed, 'open': defect_total - defect_closed,
                         'by_status': sorted(by_status.items(), key=lambda x: (-x[1], x[0]))},
        'wbs': wbs,
        'risks': risks,
        'evidence': evidence,
        'package': package,
        'package_name': _artifact_name(package),
        'checks': checks, 'signoffs': signs,
        'missing': [],
    }
    if not batch:
        report['missing'].append('未找到该版本的部门测试批次')
    if not wbs:
        report['missing'].append('未找到该版本的 WBS 交付任务')
    if not demands:
        report['missing'].append('未找到该版本的需求工单')
    if not package:
        report['missing'].append('未找到版本文件（发布版本包）')
    if not (test.get('reports') or []):
        report['missing'].append('未找到部门测试原始报告')
    return report


def render_html(report):
    if has_request_context():
        return render_template('fc_report.html', report=report)
    # 后台线程生成时没有请求上下文，绕过 context processor，直接渲染。
    return current_app.jinja_env.get_template('fc_report.html').render(report=report)


def build_docx(report):
    r = report
    t = r['test']
    blocks = [
        ('title', r['title']),
        ('subtitle', '报告编号 %s · 生成 %s · %s' % (r['report_no'], r['generated_at'],
                                                '发布评审稿' if r['phase'] == 'review' else '发布终稿')),
        ('h1', '一、版本范围'),
        ('kv', [
            ['产品', '%s（%s）' % (r['product_name'], r['product_code'])],
            ['版本', r['version_no']],
            ['版本类型', r['vtype'] or '未填写'],
            ['版本状态', r['version_status'] or '未填写'],
            ['发布评审状态', r['review_status'] or '未提交'],
            ['冻结日期', r['scope']['freeze_date'] or '未填写'],
            ['测试日期', r['scope']['test_date'] or '未填写'],
            ['计划发布日期', r['scope']['release_date'] or '未填写'],
            ['涉及模块', r['scope']['modules']],
            ['接口变更', r['scope']['interface_change']],
            ['回归范围', r['scope']['regression_scope']],
            ['目标客户', r['scope']['target_customers']],
            ['升级路径', r['scope']['upgrade_path']],
            ['回滚方案', r['scope']['rollback_plan']],
        ]),
        ('h1', '二、版本说明'),
        ('p', r['release_note'] or '未填写版本说明。'),
        ('h1', '三、需求闭环'),
        ('kv', [['需求总数', str(r['demand_stats']['total'])], ['已关闭', str(r['demand_stats']['closed'])],
                ['未关闭', str(r['demand_stats']['open'])] ]),
        ('table', ['需求单号', '标题', '状态', '负责人', '优先级'],
         [[d.get('no') or '', (d.get('title') or '')[:40], d.get('status') or '', d.get('owner') or '',
           d.get('priority') or ''] for d in r['demands']] or [['未找到', '', '', '', '']]),
        ('h1', '四、测试任务与执行结果'),
        ('kv', [
            ['测试批次', t['batch_no'] or '未找到'],
            ['测试任务', t['campaign'] or '未找到'],
            ['测试轮次', t['round'] or '未找到'],
            ['测试负责人', t['test_owner'] or '缺失'],
            ['测试窗口', '%s ~ %s' % (t['start'] or '缺失', t['end'] or '缺失')],
            ['用例总数', str(t['total'])],
            ['通过 / 失败 / 阻塞', '%s / %s / %s' % (t['passed'], t['failed'], t['blocked'])],
            ['通过率', t['pass_rate']],
            ['测试结论', t['conclusion'] or '未填写'],
            ['完成时遗留缺陷', str(t['open_defects_at_complete'] if t['open_defects_at_complete'] is not None else '未记录')],
        ]),
        ('h1', '五、缺陷统计'),
        ('kv', [['缺陷总数', str(r['defect_stats']['total'])], ['已关闭', str(r['defect_stats']['closed'])],
                ['未关闭', str(r['defect_stats']['open'])] ]),
        ('table', ['缺陷号', '描述', '状态', '严重度', '优先级', '处理人'],
         [[d.get('bug_no') or '', (d.get('description') or '')[:40], d.get('status') or '',
           d.get('severity') or '', d.get('priority') or '', d.get('assignee') or ''] for d in r['defects']]
         or [['未记录', '', '', '', '', '']]),
        ('h1', '六、版本交付任务（WBS）'),
        ('table', ['任务', '负责人', '参与人', '计划', '实际开始', '实际结束', '关闭结果'],
         [[w['name'][:35], w['owner'], (w['participants'] or '')[:25],
           '%s ~ %s' % (w['plan_start'], w['plan_end']), w['actual_start'], w['actual_end'], w['closure']]
          for w in r['wbs']] or [['未找到', '', '', '', '', '', '']]),
        ('h1', '七、风险、遗留与证据'),
        ('bullet', r['risks'] or ['未记录风险']),
        ('table', ['资料', '类型', '说明'],
         [[e.get('name') or '', e.get('type') or '', e.get('note') or ''] for e in r['evidence']]
         or [['未找到', '', '']]),
        ('h1', '八、发布评审记录'),
        ('table', ['检查项', '结果', '证据', '检查人', '检查时间'],
         [[c.get('label') or '', c.get('result') or '', c.get('evidence') or '',
           c.get('checked_by') or '', c.get('checked_at') or ''] for c in r['checks']] or [['未记录', '', '', '', '']]),
        ('table', ['角色', '评审人', '结论', '意见', '时间'],
         [[s.get('role') or '', s.get('reviewer') or '', s.get('verdict') or '',
           s.get('comment') or '', s.get('signed_at') or ''] for s in r['signoffs']] or [['未记录', '', '', '', '']]),
        ('small', '本报告由资料中心自动汇总；部门测试原始报告、版本说明、版本文件见发布资料包。'),
    ]
    if r['missing']:
        blocks.append(('h1', '九、资料完整性提示'))
        blocks.append(('bullet', r['missing']))
    return docx_builder.build(r['title'], blocks)
