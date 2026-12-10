# -*- coding: utf-8 -*-
"""v17.8.12.1 全场景回归：页面、数据口径、文件、双确认与任务闭环。

用法：
    python scripts/regression_v17813.py <app 目录>

脚本不启动端口，使用 Flask test client；对每个核心页面做 200/302 校验，
并直接读取 SQLite 校验跨插件数据口径。发现非 2xx 或口径不一致会以非 0 退出。
"""
import io
import json as _json_g
import os
import re
import sqlite3
import sys
import traceback
import uuid

APP_DIR = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else '.')
sys.path.insert(0, APP_DIR)
os.chdir(APP_DIR)

import app as A  # noqa: E402
import version_chain as VC  # noqa: E402
A.app.config['TESTING'] = True
A.app.config['PROPAGATE_EXCEPTIONS'] = False
C = A.app.test_client()

QT = os.path.join(APP_DIR, 'data', 'dept_testing.db')
DEM = os.path.join(APP_DIR, 'data', 'demand_order.db')
VP = os.path.join(APP_DIR, 'data', 'version_plan.db')
B = os.path.join(APP_DIR, 'business.db')


def conn(path):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    return c


def rows(path, sql, params=()):
    c = conn(path)
    out = [dict(r) for r in c.execute(sql, params).fetchall()]
    c.close()
    return out


def one(path, sql, params=()):
    r = rows(path, sql, params)
    return r[0] if r else None


failures = []
checks = 0


def ok(cond, msg):
    global checks
    checks += 1
    if not cond:
        failures.append(msg)


def page(path, expected=(200,), label=''):
    global checks
    checks += 1
    try:
        r = C.get(path, follow_redirects=True)
        if r.status_code not in expected:
            failures.append('%s %s -> %s (expected %s)' % (label or path, path, r.status_code, expected))
        return r
    except Exception:
        failures.append('%s %s -> exception\n%s' % (label or path, path, traceback.format_exc()))
        return None


def post(path, data=None, expected=(200, 204, 302), label=''):
    global checks
    checks += 1
    try:
        r = C.post(path, data=data or {}, follow_redirects=False)
        if r.status_code not in expected:
            failures.append('%s %s -> %s (expected %s)' % (label or path, path, r.status_code, expected))
        return r
    except Exception:
        failures.append('%s %s -> exception\n%s' % (label or path, path, traceback.format_exc()))
        return None


def login():
    global checks
    checks += 1
    r = C.post('/login', data={'username': 'admin', 'password': 'admin123'}, follow_redirects=True)
    if r.status_code != 200:
        failures.append('login -> %s' % r.status_code)
    return r


def test_counts_and_integrity():
    counts = {
        'products': one(VP, 'SELECT COUNT(*) c FROM version_plan_products')['c'],
        'versions': one(VP, 'SELECT COUNT(*) c FROM version_plan_versions')['c'],
        'demands': one(DEM, 'SELECT COUNT(*) c FROM demand_order_orders')['c'],
        'campaigns': one(QT, 'SELECT COUNT(*) c FROM qt_campaigns')['c'],
        'rounds': one(QT, 'SELECT COUNT(*) c FROM qt_rounds')['c'],
        'batches': one(QT, 'SELECT COUNT(*) c FROM dt_batches')['c'],
        'cases': one(QT, "SELECT COUNT(*) c FROM qt_cases WHERE deleted_at IS NULL")['c'],
        'baseline': one(QT, "SELECT COUNT(*) c FROM qt_cases WHERE deleted_at IS NULL AND case_kind='baseline'")['c'],
        'suites': one(QT, 'SELECT COUNT(*) c FROM qt_case_suites')['c'],
        'defects': one(QT, 'SELECT COUNT(*) c FROM qt_defects')['c'],
        'bundles': one(QT, 'SELECT COUNT(*) c FROM qt_transfer_bundles')['c'],
        'artifacts': one(QT, 'SELECT COUNT(*) c FROM qt_artifacts')['c'],
        'reports': one(QT, 'SELECT COUNT(*) c FROM qt_reports')['c'],
        'wbs_projects': one(B, 'SELECT COUNT(*) c FROM wbs_projects')['c'],
        'wbs_tasks': one(B, 'SELECT COUNT(*) c FROM wbs_tasks')['c'],
    }
    for key, minimum in [('products', 8), ('versions', 24), ('demands', 150), ('campaigns', 14),
                         ('rounds', 14), ('batches', 14), ('cases', 220), ('baseline', 100),
                         ('suites', 6), ('defects', 30), ('bundles', 14), ('reports', 5),
                         ('wbs_projects', 12), ('wbs_tasks', 50)]:
        ok(counts[key] >= minimum, 'count %s=%s < %s' % (key, counts[key], minimum))
    print('COUNTS', counts)

    checks_sql = [
        ('campaign_without_round', 'SELECT COUNT(*) c FROM qt_campaigns c LEFT JOIN qt_rounds r ON r.campaign_id=c.id WHERE r.id IS NULL'),
        ('round_without_campaign', 'SELECT COUNT(*) c FROM qt_rounds r LEFT JOIN qt_campaigns c ON c.id=r.campaign_id WHERE c.id IS NULL'),
        ('round_without_batch', 'SELECT COUNT(*) c FROM qt_rounds r LEFT JOIN dt_batches b ON b.round_id=r.id WHERE b.id IS NULL'),
        ('round_case_without_case', 'SELECT COUNT(*) c FROM qt_case_suites s LEFT JOIN qt_case_suite_items i ON i.suite_id=s.id LEFT JOIN qt_cases c ON c.id=i.case_id WHERE c.id IS NULL'),
        ('exec_without_round', 'SELECT COUNT(*) c FROM qt_executions e LEFT JOIN qt_rounds r ON r.id=e.round_id WHERE r.id IS NULL'),
        ('defect_without_round', 'SELECT COUNT(*) c FROM qt_defects d LEFT JOIN qt_rounds r ON r.id=d.round_id WHERE r.id IS NULL'),
        ('transfer_without_round', 'SELECT COUNT(*) c FROM qt_transfers t LEFT JOIN qt_rounds r ON r.id=t.round_id WHERE r.id IS NULL'),
        ('artifact_without_bundle', 'SELECT COUNT(*) c FROM qt_artifacts a LEFT JOIN qt_transfer_bundles b ON b.id=a.bundle_id WHERE a.bundle_id>0 AND b.id IS NULL'),
        ('primary_bundle_without_artifact', 'SELECT COUNT(*) c FROM qt_transfer_bundles b LEFT JOIN qt_artifacts a ON a.id=b.primary_artifact_id WHERE b.primary_artifact_id>0 AND a.id IS NULL'),
    ]
    for name, sql in checks_sql:
        ok(one(QT, sql)['c'] == 0, 'orphan %s=%s' % (name, one(QT, sql)['c']))

    # 每个任务都必须有可执行范围
    camps = rows(QT, 'SELECT c.id, c.name, c.target_version, r.id rid, r.status rstatus, t.confirm_status '
                     'FROM qt_campaigns c LEFT JOIN qt_rounds r ON r.campaign_id=c.id '
                     'LEFT JOIN qt_transfers t ON t.round_id=r.id ORDER BY c.id')
    for c in camps:
        ok(bool(c['rid']), 'task %s has no round' % c['id'])
        if c['rid']:
            n = one(QT, 'SELECT COUNT(*) c FROM qt_iter_cases WHERE round_id=?', (c['rid'],))['c']
            ok(n > 0, 'task %s round %s scope=%s' % (c['id'], c['rid'], n))

    # 已完成轮次的转测单必须同步为已完成
    bad = rows(QT, "SELECT r.id, r.status, t.confirm_status FROM qt_rounds r "
                   "LEFT JOIN qt_transfers t ON t.round_id=r.id "
                   "WHERE r.status='已完成' AND COALESCE(t.confirm_status,'')<>'已完成'")
    ok(not bad, 'completed rounds with non-completed transfer: %s' % bad[:5])

    # 执行中的轮次必须至少完成测试侧接测；待确认状态不能提前执行
    bad = rows(QT, "SELECT r.id, r.status, t.confirm_status FROM qt_rounds r "
                   "LEFT JOIN qt_transfers t ON t.round_id=r.id "
                   "WHERE r.status='测试中' AND COALESCE(t.confirm_status,'') NOT IN ('已接收','已完成')")
    ok(not bad, 'testing rounds before test accept: %s' % bad[:5])

    # 待研发确认/待测试接收的轮次不能有执行记录
    early = rows(QT, "SELECT r.id, r.status, t.confirm_status, COUNT(e.id) n FROM qt_rounds r "
                     "LEFT JOIN qt_transfers t ON t.round_id=r.id "
                     "LEFT JOIN qt_executions e ON e.round_id=r.id "
                     "WHERE r.status IN ('待研发确认','待测试接收') GROUP BY r.id HAVING n>0")
    ok(not early, 'pending rounds executed early: %s' % early[:5])

    # 缺陷核心字段必须齐全（v17.8.11 新增的字段）
    missing = one(QT, "SELECT COUNT(*) c FROM qt_defects WHERE COALESCE(severity,'')='' OR "
                      "COALESCE(priority,'')='' OR COALESCE(defect_type,'')='' OR "
                      "COALESCE(environment,'')='' OR COALESCE(found_version,'')='' OR "
                      "COALESCE(reproduce_steps,'')='' OR COALESCE(expected_result,'')='' OR "
                      "COALESCE(actual_result,'')=''")['c']
    ok(missing == 0, 'defects missing core fields=%s' % missing)

    # 基础用例可编辑/可停用，套件引用的是基础用例
    bad_suite = one(QT, "SELECT COUNT(*) c FROM qt_case_suite_items i JOIN qt_cases c ON c.id=i.case_id "
                        "WHERE c.case_kind<>'baseline'")['c']
    ok(bad_suite == 0, 'suite contains non-baseline cases=%s' % bad_suite)

    return counts


def test_pages():
    first_camp = one(QT, 'SELECT id FROM qt_campaigns ORDER BY id LIMIT 1')['id']
    first_round = one(QT, 'SELECT id FROM qt_rounds WHERE campaign_id=? ORDER BY id LIMIT 1', (first_camp,))['id']
    first_demand = one(DEM, 'SELECT id FROM demand_order_orders ORDER BY id LIMIT 1')['id']
    first_version = one(VP, 'SELECT version_no FROM version_plan_versions ORDER BY id LIMIT 1')['version_no']
    first_wbs = one(B, 'SELECT id FROM wbs_projects ORDER BY id LIMIT 1')['id']

    core = [
        ('/healthz', 200), ('/dept_testing/home', 200), ('/dept_testing/', 200),
        ('/dept_testing/tasks', 200), ('/dept_testing/tasks/new', 200),
        ('/dept_testing/tasks/new?product=NB2&version=4.0.0', 200),
        ('/dept_testing/assets', 200), ('/dept_testing/assets?tab=suites', 200),
        ('/dept_testing/assets?tab=baseline&page=3', 200),
        ('/dept_testing/defects', 200), ('/dept_testing/defects?status=已关闭', 200),
        ('/dept_testing/bugs', 200), ('/dept_testing/analytics', 200),
        ('/dept_testing/library', 200), ('/dept_testing/library/trace', 200),
        ('/dept_testing/settings', 200), ('/dept_testing/whitepaper', 200),
        ('/dept_testing/tasks/%s?tab=transfer&rid=%s' % (first_camp, first_round), 200),
        ('/dept_testing/tasks/%s?tab=scope&rid=%s' % (first_camp, first_round), 200),
        ('/dept_testing/tasks/%s?tab=exec&rid=%s' % (first_camp, first_round), 200),
        ('/dept_testing/tasks/%s?tab=defects&rid=%s' % (first_camp, first_round), 200),
        ('/dept_testing/tasks/%s?tab=report&rid=%s' % (first_camp, first_round), 200),
        ('/dept_testing/rounds/%s' % first_round, 200),
        ('/dept_testing/rounds/%s/report.html' % first_round, 200),
        ('/dept_testing/batch/%s' % one(QT, 'SELECT id FROM dt_batches WHERE round_id=?', (first_round,))['id'], 200),
        ('/demand_orders/', 200), ('/demand_orders/overview', 200),
        ('/demand_orders/%s' % first_demand, 200), ('/demand_orders/my', 200),
        ('/version_plan/', 200), ('/version_plan/versions', 200),
        ('/version_plan/versions/%s' % first_version, 200), ('/version_plan/products', 200),
        ('/version_plan/pool', 200), ('/version_plan/report', 200),
        ('/wbs', 200), ('/wbs/version-delivery', 200), ('/wbs/%s' % first_wbs, 200),
        ('/workflow/', 200), ('/workflow/admin', 200), ('/workflow/guide', 200),
        ('/admin/plugins', 200), ('/admin/users', 200), ('/admin/backup', 200),
        ('/admin/logs/page', 200), ('/logs', 200), ('/profile', 200),
    ]
    for path, status in core:
        page(path, (status,))
    pg = page('/demand_orders/new', (200,), 'new demand form')
    html = pg.get_data(as_text=True) if pg is not None else ''
    ok('应用侧需求' in html and '应用投需求' not in html, 'demand source typo remains')
    ok('req-star' in html and '#dc2626' in html, 'global required-star style missing')
    for path in ['/dept_testing/campaigns', '/dept_testing/rounds/%s' % first_round]:
        page(path, (200,))
    page('/dept_testing/campaigns/new', (405,))
    post('/dept_testing/campaigns/new', expected=(302,), label='old campaign create post')
    # 全部任务五页签
    for c in rows(QT, 'SELECT c.id, r.id rid FROM qt_campaigns c JOIN qt_rounds r ON r.campaign_id=c.id'):
        for tab in ('transfer', 'scope', 'exec', 'defects', 'report'):
            page('/dept_testing/tasks/%s?tab=%s&rid=%s' % (c['id'], tab, c['rid']), (200,))
        page('/dept_testing/campaigns/%s/trace' % c['id'], (200,), 'trace %s' % c['id'])
    # 全部版本、需求、WBS 项目与批次
    for v in rows(VP, 'SELECT version_no FROM version_plan_versions ORDER BY id'):
        page('/version_plan/versions/%s' % v['version_no'], (200,), 'version %s' % v['version_no'])
    for d in rows(DEM, 'SELECT id FROM demand_order_orders ORDER BY id LIMIT 80'):
        page('/demand_orders/%s' % d['id'], (200,), 'demand %s' % d['id'])
    for w in rows(B, 'SELECT id FROM wbs_projects ORDER BY id'):
        page('/wbs/%s' % w['id'], (200,), 'wbs %s' % w['id'])
    for b in rows(QT, 'SELECT id FROM dt_batches ORDER BY id'):
        page('/dept_testing/batch/%s' % b['id'], (200,), 'batch %s' % b['id'])
    # 文件下载
    for a in rows(QT, 'SELECT id, stored_name, campaign_id, round_id FROM qt_artifacts LIMIT 40'):
        page('/dept_testing/artifacts/%s/download' % a['id'], (200,), 'artifact %s' % a['id'])
    # 缺陷全部可打开详情
    for d in rows(QT, 'SELECT id, campaign_id FROM qt_defects LIMIT 50'):
        page('/dept_testing/tasks/%s/defects/%s/edit' % (d['campaign_id'], d['id']), (200,), 'defect %s' % d['id'])


def test_asset_edit():
    """基础用例可新增、可停用再启用，验证可编辑闭环。"""
    base = one(QT, "SELECT id, status FROM qt_cases WHERE case_kind='baseline' AND status='active' ORDER BY id LIMIT 1")
    if not base:
        ok(False, 'no active baseline case for edit test')
        return
    before = one(QT, 'SELECT COUNT(*) c FROM qt_cases WHERE case_kind="baseline"')['c']
    post('/dept_testing/assets/baseline/%s/toggle' % base['id'], expected=(302,), label='baseline disable')
    after = one(QT, 'SELECT status FROM qt_cases WHERE id=?', (base['id'],))
    ok(after['status'] == 'disabled', 'baseline toggle disable failed: %s' % after)
    post('/dept_testing/assets/baseline/%s/toggle' % base['id'], expected=(302,), label='baseline enable')
    ok(one(QT, 'SELECT status FROM qt_cases WHERE id=?', (base['id'],))['status'] == 'active',
       'baseline toggle enable failed')

    payload = {
        'title': '回归新增基础用例 · 冒烟检查', 'priority': '中', 'case_type': '手动',
        'test_env': '内场', 'product_code': 'NB2', 'module': '全模块', 'maintainer': 'admin',
        'status': 'active', 'design_method': '回归断言',
        'precondition': '基线包已烧录', 'steps': '1. 上电；2. 检查业务；3. 查看日志',
        'expected': '业务正常、日志完整',
    }
    post('/dept_testing/assets/baseline/save', data=payload, expected=(302,), label='baseline create')
    ok(one(QT, 'SELECT COUNT(*) c FROM qt_cases WHERE case_kind="baseline"')['c'] == before + 1,
       'baseline create count mismatch')


def create_task_e2e():
    """在 NB2 4.0.0（开发中）上跑一次真实创建、双确认、执行、缺陷、完成。

    v17.8.20 起转测门禁要求版本状态为开发中/测试中；clean seed 的 4.0.0 是开发中，
    接测后会自动写回测试中，供后面的发布评审用例继续使用。
    """
    product, version = 'NB2', '4.0.0'
    # 回归可重复执行：上一轮会把 4.0.0 走到“已发布”，并留下一个活动测试任务。
    # 先把历史回归任务归档、版本退回开发中，确保这一轮仍从“首次转测”开始，
    # 不依赖演示库恰好停在某个状态。
    qc = conn(QT)
    archived_version = version + '#REG-ARCHIVE'
    qc.execute("UPDATE qt_campaigns SET archived_at=COALESCE(NULLIF(archived_at,''),datetime('now','localtime')), "
               "target_version=? WHERE COALESCE(product_code,'')=? AND COALESCE(target_version,'')=?",
               (archived_version, product, version))
    qc.execute("UPDATE qt_rounds SET version_no=? WHERE campaign_id IN "
               "(SELECT id FROM qt_campaigns WHERE target_version=?)", (archived_version, archived_version))
    qc.execute("UPDATE dt_batches SET version_no=? WHERE campaign_id IN "
               "(SELECT id FROM qt_campaigns WHERE target_version=?)", (archived_version, archived_version))
    qc.commit(); qc.close()
    vc = conn(VP)
    vc.execute("UPDATE version_plan_versions SET status='开发中', release_review_status='', "
               "release_reviewer='', release_review_note='', status_override='' "
               "WHERE version_no=? AND product_code=?", (version, product))
    vc.commit(); vc.close()
    before = one(QT, 'SELECT COUNT(*) c FROM qt_campaigns')['c']
    r = page('/dept_testing/tasks/new?product=%s&version=%s' % (product, version), (200,), 'new preview')
    if r is not None:
        text = r.get_data(as_text=True)
        ok('4.0.0' in text and '已有测试任务' not in text, 'new preview did not show ready version')

    data = {
        'product': product, 'version': version,
        'software_version_code': 'NB2-400-REG-%s' % uuid.uuid4().hex[:8].upper(),
        'owner': 'admin', 'product_manager': '张产品', 'test_manager': '王测试',
        'plan_release_date': '2027-04-05', 'test_start_date': '2027-03-20', 'test_end_date': '2027-03-30',
        'description': '回归专用：NB2 4.0.0',
        'new_features': '安全启动、诊断链路', 'regression_defects': '上一版本遗留 1 项',
        'basic_features': '核心业务、升级回滚、日志',
        'focus_points': '安全启动、异常恢复',
        'extra_items': '新增设计|安全启动校验|需覆盖签名失败\n回归缺陷|弱网重连|复测',
        'files': (io.BytesIO(b'REG-E2E-PACKAGE'), 'NB2_4.0.0_reg.zip'),
        'file_note': '回归专用主包',
    }
    rr = post('/dept_testing/tasks/new', data=data, expected=(302,), label='create task')
    if rr is None:
        return
    loc = rr.headers.get('Location', '')
    ok('/dept_testing/tasks/' in loc, 'create task did not redirect to task: %s' % loc)
    after = one(QT, 'SELECT COUNT(*) c FROM qt_campaigns')['c']
    ok(after == before + 1, 'campaign count not increased after create: %s -> %s' % (before, after))
    cid = int(loc.split('/tasks/')[1].split('?')[0]) if '/tasks/' in loc else 0
    camp = one(QT, 'SELECT * FROM qt_campaigns WHERE id=?', (cid,))
    ok(camp and camp['target_version'] == version, 'new campaign version mismatch: %s' % camp)
    tr = one(QT, "SELECT * FROM qt_transfers WHERE round_id=(SELECT id FROM qt_rounds WHERE campaign_id=? ORDER BY id DESC LIMIT 1)", (cid,))
    ok(tr and tr['confirm_status'] == '待研发确认', 'new task not pending dev: %s' % (tr and tr['confirm_status']))
    rid = tr['round_id']

    # 再提交同版本，应被已有任务拦截，不能新增（不能复用已消费的文件流）
    payload2 = {k: v for k, v in data.items() if k not in ('files', 'file_note')}
    payload2['software_version_code'] = data['software_version_code'] + '-2'
    rr2 = post('/dept_testing/tasks/new', data=payload2, expected=(302,), label='duplicate create')
    ok(one(QT, 'SELECT COUNT(*) c FROM qt_campaigns')['c'] == after, 'duplicate create added a campaign')

    # 产品负责人把三个方向挂给同一个人，必须被拒；三方向必须是三个不同确认人
    login_as('zhang.pm')
    dev_form = {
        'round_id': str(rid), 'software_version_code': tr['software_version_code'], 'dev_scope_present': '1',
        'dev_protocol': '协议栈：仅改重连状态机，不改报文格式',
        'dev_iot': '物联网：仅调整重传阈值，不改射频参数',
        'dev_platform': '平台侧：仅新增回滚入口，不改升级主流程',
        'dev_owner_protocol': 'zhang.pm', 'dev_owner_iot': 'zhang.pm', 'dev_owner_platform': 'zhang.pm',
    }
    rsame = C.post('/dept_testing/tasks/%s/transfer/save' % cid, data=dev_form, follow_redirects=True)
    ok(rsame.status_code == 200 and '三个不同的研发确认人' in rsame.get_data(as_text=True),
       'same dev assignee was not rejected')
    ok(one(QT, 'SELECT dev_confirm_json FROM qt_transfers WHERE id=?', (tr['id'],))['dev_confirm_json'] == (tr.get('dev_confirm_json') or ''),
       'rejected dev assignee still wrote confirmation json')
    dev_form.update({'dev_owner_protocol': 'admin', 'dev_owner_iot': 'wu.dev', 'dev_owner_platform': 'zhao.dev'})
    post('/dept_testing/tasks/%s/transfer/save' % cid, data=dev_form, expected=(302,), label='distinct dev assignees')
    tr = one(QT, 'SELECT * FROM qt_transfers WHERE round_id=?', (rid,))
    dev = _json_g.loads(tr.get('dev_confirm_json') or '{}')
    ok((dev.get('assignees') or {}).get('iot') == 'wu.dev' and (dev.get('assignees') or {}).get('platform') == 'zhao.dev',
       'distinct dev assignees not saved: %s' % (dev.get('assignees')))
    login_as('admin')
    post('/dept_testing/tasks/%s/transfer/dev-confirm-direction' % cid, data={
        'direction': 'protocol', 'dev_protocol': '协议栈：仅改重连状态机，不改报文格式', 'dev_ok_protocol': '1',
    }, expected=(302,), label='dev confirm protocol')
    tr = one(QT, 'SELECT * FROM qt_transfers WHERE round_id=?', (rid,))
    ok(tr['confirm_status'] == '待研发确认', 'one dev direction advanced status=%s' % tr['confirm_status'])
    ok('"confirmed": true' in (tr.get('dev_confirm_json') or ''), 'protocol confirmation not recorded')
    login_as('wu.dev')
    post('/dept_testing/tasks/%s/transfer/dev-confirm-direction' % cid, data={
        'direction': 'iot', 'dev_iot': '物联网：仅调整重传阈值，不改射频参数', 'dev_ok_iot': '1',
    }, expected=(302,), label='dev confirm iot')
    tr = one(QT, 'SELECT * FROM qt_transfers WHERE round_id=?', (rid,))
    ok(tr['confirm_status'] == '待研发确认', 'two dev directions advanced status=%s' % tr['confirm_status'])
    login_as('zhao.dev')
    post('/dept_testing/tasks/%s/transfer/dev-confirm-direction' % cid, data={
        'direction': 'platform', 'dev_platform': '平台侧：仅新增回滚入口，不改升级主流程', 'dev_ok_platform': '1',
    }, expected=(302,), label='dev confirm platform')
    tr = one(QT, 'SELECT * FROM qt_transfers WHERE round_id=?', (rid,))
    ok(tr['confirm_status'] == '待测试接收', 'three direction confirm status=%s' % tr['confirm_status'])
    login_as('admin')
    post('/dept_testing/tasks/%s/transfer/test-accept' % cid, data={'accept_check': '1'}, expected=(302,), label='test accept')
    tr = one(QT, 'SELECT * FROM qt_transfers WHERE round_id=?', (rid,))
    ok(tr['confirm_status'] == '已接收', 'test accept status=%s' % tr['confirm_status'])

    # 新任务的版本没有预先做定制用例时，从测试范围带入基础回归套件
    suite = one(QT, "SELECT id FROM qt_case_suites WHERE product_code='NB2' AND status='active' ORDER BY id LIMIT 1")
    if suite:
        post('/dept_testing/tasks/%s/scope/suite' % cid, data={'suite_id': suite['id']},
             expected=(302,), label='scope suite')
    cases = rows(QT, 'SELECT case_id FROM qt_iter_cases WHERE round_id=? ORDER BY case_id', (rid,))
    ok(len(cases) >= 8, 'new task scope too small=%s' % len(cases))
    for x in cases:
        post('/dept_testing/tasks/%s/exec/save' % cid,
             data={'case_id': x['case_id'], 'result': 'pass', 'actual': '回归通过', 'remark': 'REG_E2E'},
             expected=(302,), label='exec case %s' % x['case_id'])

    # 缺陷登记与字段落库
    req = one(QT, 'SELECT id FROM qt_requirements WHERE campaign_id=? ORDER BY id LIMIT 1', (cid,))
    d = {
        'description': '回归缺陷：异常恢复超时', 'severity': '严重', 'priority': 'P1',
        'defect_type': '功能', 'assignee': '李研发', 'environment': '内场',
        'found_version': version, 'reproduce_steps': '1. 断电；2. 重启；3. 观察恢复时间',
        'expected_result': '30s 内恢复', 'actual_result': '42s 恢复',
    }
    if req:
        d['requirement_id'] = req['id']
    post('/dept_testing/tasks/%s/defects/add' % cid, data=d, expected=(302,), label='defect add')
    defect = one(QT, 'SELECT * FROM qt_defects WHERE campaign_id=? ORDER BY id DESC LIMIT 1', (cid,))
    ok(defect and defect['severity'] == '严重' and defect['expected_result'] == '30s 内恢复',
       'new defect fields missing: %s' % defect)

    post('/dept_testing/tasks/%s/complete' % cid,
         data={'conclusion': '通过', 'waiver': '回归用例：1 条缺陷待研发修复，影响单场景，已记录风险并转下版。'},
         expected=(302,), label='complete')
    rd = one(QT, 'SELECT * FROM qt_rounds WHERE id=?', (rid,))
    ok(rd and rd['status'] == '已完成', 'round not completed: %s' % rd)
    tr = one(QT, 'SELECT * FROM qt_transfers WHERE round_id=?', (rid,))
    ok(tr['confirm_status'] == '已完成', 'completed transfer status=%s' % tr['confirm_status'])
    page('/dept_testing/rounds/%s/report.html' % rid, (200,), 'new report')


def test_iteration_change_fields():
    """迭代必须能写修改点、挂修复缺陷，并把缺陷带进转测单与测试范围。"""
    cid = 5  # CM5 2.0.0，演示库固定任务
    camp = one(QT, 'SELECT * FROM qt_campaigns WHERE id=?', (cid,))
    ok(camp and camp['target_version'] == '2.0.0', 'iteration seed campaign missing')
    before = one(QT, 'SELECT COUNT(*) c FROM qt_rounds WHERE campaign_id=?', (cid,))['c']
    rr = post('/dept_testing/campaigns/%s/rounds/new' % cid,
              data={'version_no': '2.0.1-REG',
                    'name': '2.0.1 回归迭代',
                    'description': '回归修复：低温启动失败、远程诊断通道加固',
                    'fix_defect_ids': ['8', '22']},
              expected=(302,), label='iteration create')
    if rr is None:
        return
    loc = rr.headers.get('Location', '')
    m = re.search(r'/rounds/(\d+)', loc)
    ok(bool(m), 'iteration create redirect lacks round id: %s' % loc)
    if not m:
        return
    rid = int(m.group(1))
    rd = one(QT, 'SELECT * FROM qt_rounds WHERE id=?', (rid,))
    ok(rd and rd['description'] == '回归修复：低温启动失败、远程诊断通道加固',
       'iteration description missing: %s' % (rd and rd.get('description')))
    fixes = rows(QT, 'SELECT defect_id FROM qt_round_fix_defects WHERE round_id=? ORDER BY defect_id', (rid,))
    ok([x['defect_id'] for x in fixes] == [8, 22], 'iteration fix defects=%s' % fixes)
    scoped = one(QT, 'SELECT COUNT(*) c FROM qt_iter_cases WHERE round_id=?', (rid,))['c']
    ok(scoped > 0, 'new iteration inherited scope is empty')

    pg = page('/dept_testing/tasks/%s?tab=transfer&rid=%s' % (cid, rid), (200,), 'iteration fields page')
    if pg is not None:
        ok('本迭代修改点' in pg.text and 'BUG-0008' in pg.text, 'iteration fields not rendered')
    post('/dept_testing/tasks/%s/transfer/save' % cid,
         data={'round_id': rid,'software_version_code': 'CM5-201-REG-001',
               'hw_sn': 'CM5-SN-201', 'download_url': 'http://build.local/cm5/2.0.1',
               'product_manager': '张产品', 'test_manager': '王测试',
               'focus_points': '低温启动、远程诊断', 'new_features': '',
               'regression_present': '1', 'regression_defect_ids': ['8', '22'],
               'regression_defects': '补充：低温启动重试',
               'basic_features': '核心链路', 'extra_items': '协议栈|新增超时控制|需回归重连'},
         expected=(302,), label='iteration transfer save')
    tr = one(QT, 'SELECT * FROM qt_transfers WHERE round_id=?', (rid,))
    codes = [x for x in (tr.get('regression_defect_nos') or '').replace(' ', '').split(',') if x] if tr else []
    ok(tr and 'BUG-0008' in tr.get('regression_defect_nos', '') and 'BUG-0022' in tr.get('regression_defect_nos', ''),
       'iteration transfer defect codes=%s' % (tr and tr.get('regression_defect_nos')))
    ok(tr and tr.get('software_version_code') == 'CM5-201-REG-001', 'iteration transfer code missing')
    # 缺陷关联的用例 157 必须进入本轮范围
    case157 = one(QT, 'SELECT 1 FROM qt_iter_cases WHERE round_id=? AND case_id=157', (rid,))
    ok(bool(case157), 'regression defect case 157 not in iteration scope')
    # 同任务内版本号重复必须被拦截
    rr2 = post('/dept_testing/campaigns/%s/rounds/new' % cid,
               data={'version_no': '2.0.1-REG', 'description': '重复版本'}, expected=(302,), label='duplicate iteration')
    ok(one(QT, 'SELECT COUNT(*) c FROM qt_rounds WHERE campaign_id=?', (cid,))['c'] == before + 1,
       'duplicate iteration added a round')


def login_as(username):
    """切换账号；回归里要验证“测试侧提交、产品负责人审批”的角色边界。"""
    global checks
    checks += 1
    C.get('/logout', follow_redirects=True)
    r = C.post('/login', data={'username': username, 'password': 'admin123'}, follow_redirects=True)
    if r.status_code != 200:
        failures.append('login %s -> %s' % (username, r.status_code))


def test_new_guards_and_release():
    """v17.8.17.0：建任务权限/测试范围权限/接测前退回/WBS 周期回填/发布审批完整链路。"""
    # 0) 测试范围只能由测试负责人维护，产品负责人不能替测试侧选范围
    case = one(QT, "SELECT id FROM qt_cases WHERE case_kind='baseline' AND product_code='GW2' "
                   "AND id NOT IN (SELECT case_id FROM qt_iter_cases WHERE round_id=4) LIMIT 1")
    before_scope = one(QT, 'SELECT COUNT(*) c FROM qt_iter_cases WHERE round_id=4')['c']
    login_as('zhang.pm')
    if case:
        post('/dept_testing/tasks/4/scope/cases?rid=4', data={'case_ids': str(case['id'])},
             expected=(302,), label='product owner cannot change scope')
    after_scope = one(QT, 'SELECT COUNT(*) c FROM qt_iter_cases WHERE round_id=4')['c']
    ok(after_scope == before_scope, 'product owner changed test scope: %s -> %s' % (before_scope, after_scope))

    # 1) 新建测试任务是公开业务：普通用户也能发起，建好后按 owner 收口
    before = one(QT, "SELECT COUNT(*) c FROM qt_campaigns WHERE target_version='4.4.0'")['c']
    login_as('wang.qa')
    post('/dept_testing/tasks/new', data={
        'product': 'GW2', 'version': '4.4.0', 'owner': 'wang.qa',
        'test_start_date': '2027-02-25', 'test_end_date': '2027-03-05',
        'software_version_code': 'GW2-REG-OPEN-CREATE'}, expected=(302,), label='tester can create task')
    after = one(QT, "SELECT COUNT(*) c FROM qt_campaigns WHERE target_version='4.4.0'")['c']
    ok(after == before + 1, '普通用户未能新建测试任务：%s -> %s' % (before, after))

    # 2) 测试负责人不能填一个不存在的人，避免任务没人能接测
    before = after
    login_as('admin')
    post('/dept_testing/tasks/new', data={
        'product': 'GW2', 'version': '4.4.0', 'owner': '查无此人',
        'test_start_date': '2027-02-25', 'test_end_date': '2027-03-05',
        'software_version_code': 'GW2-REG-BAD-OWNER'}, expected=(200, 302), label='invalid owner blocked')
    after = one(QT, "SELECT COUNT(*) c FROM qt_campaigns WHERE target_version='4.4.0'")['c']
    ok(after == before, 'invalid test owner still created a task')

    # 3) 待测试接收阶段，测试负责人可以把包退回研发修改
    login_as('wang.qa')
    post('/dept_testing/tasks/11/transfer/reopen?rid=11', data={
        'reason': '回归：转测包版本号与转测单不一致'}, expected=(302,), label='reopen before accept')
    tr = one(QT, 'SELECT confirm_status FROM qt_transfers WHERE round_id=11')
    ok(tr and tr['confirm_status'] == '待研发确认', 'reopen before accept status=%s' % (tr or {}))

    # 4) 测试侧提交发布审批，产品负责人只勾部分需求/缺陷 → 有条件发布
    login_as('admin')
    # v17.8.28.3：版本交付任务未完成时不允许提交发布；回归前先按事实完成客户验证包与发布材料。
    c = conn(B)
    c.execute("UPDATE wbs_tasks SET status='已完成', progress=100 "
              "WHERE version_no='4.0.0' AND version_product='NB2'")
    c.commit(); c.close()
    post('/version_plan/versions/4.0.0/release?product=NB2', data={
        'content': 'NB2 4.0.0 回归发布说明：温度分级降频、运营商配置自适应、出厂参数校验。',
        'rollback_plan': '回滚到 3.6.0，保留旧配置包。'}, expected=(302,), label='release note')
    post('/version_plan/versions/4.0.0/release/submit?product=NB2', data={
        'note': '部门测试批次已完成，提交发布审批'}, expected=(302,), label='release submit')
    v = one(VP, "SELECT status, release_reviewer FROM version_plan_versions WHERE version_no='4.0.0' AND product_code='NB2'")
    ok(v and v['status'] == '待发布评审', 'release submit status=%s' % (v or {}))
    login_as('zhang.pm')
    pg = page('/version_plan/versions/4.0.0?product=NB2', (200,), 'release review page')
    if pg is not None:
        ok('<title>4.0.0 · 版本规划管理</title>' in pg.text, 'release page title polluted by script block')
    demand = one(DEM, "SELECT id FROM demand_order_orders WHERE version_no='4.0.0' ORDER BY id LIMIT 1")
    post('/version_plan/versions/4.0.0/release/review?product=NB2', data={
        'result': 'pass', 'note': '一条需求先随版本关闭，其余遗留到下个迭代；缺陷留待修复。',
        'demand_closed': str(demand['id']) if demand else ''}, expected=(302,), label='conditional release review')
    v = one(VP, "SELECT status, release_type, release_confirm_json FROM version_plan_versions WHERE version_no='4.0.0' AND product_code='NB2'")
    ok(v and v['status'] == '已发布', 'release review status=%s' % (v or {}))
    ok(v and v['release_type'] == '有条件发布', 'partial closure should be conditional: %s' % (v or {}))
    ok(v and '"open_defect_ids"' in (v.get('release_confirm_json') or ''), 'release confirm json missing open defects')
    rel = one(VP, "SELECT content FROM version_plan_releases WHERE version_no='4.0.0' AND product_code='NB2'")
    ok(rel and '测试情况' in (rel.get('content') or ''), 'release content missing test situation')
    ok(rel and '需求闭环' in (rel.get('content') or '') and '缺陷闭环' in (rel.get('content') or ''),
       'release content missing auto closure summary')
    # 有条件发布遗留项收口：关闭一条后冻结清单应变短
    try:
        j = _json_g.loads(v.get('release_confirm_json') or '{}')
        open_d = j.get('open_demand_ids') or []
        if open_d:
            post('/version_plan/versions/4.0.0/release/leftover/close?product=NB2',
                 data={'kind': 'demand', 'item_id': open_d[0]}, expected=(302,), label='close release leftover')
            v2 = one(VP, "SELECT release_confirm_json FROM version_plan_versions WHERE version_no='4.0.0' AND product_code='NB2'")
            j2 = _json_g.loads((v2 or {}).get('release_confirm_json') or '{}')
            ok(len(j2.get('open_demand_ids') or []) == len(open_d) - 1,
               'release leftover demand was not removed from frozen list')
            # 继续收口所有遗留需求/缺陷，版本说明必须同步改成“完整发布”
            for _ in range(10):
                cur = one(VP, "SELECT release_type, release_confirm_json FROM version_plan_versions WHERE version_no='4.0.0' AND product_code='NB2'")
                cj = _json_g.loads((cur or {}).get('release_confirm_json') or '{}')
                if not cj.get('open_demand_ids') and not cj.get('open_defect_ids'):
                    break
                kind = 'demand' if cj.get('open_demand_ids') else 'defect'
                item = (cj.get('open_demand_ids') or cj.get('open_defect_ids'))[0]
                post('/version_plan/versions/4.0.0/release/leftover/close?product=NB2',
                     data={'kind': kind, 'item_id': item}, expected=(302,), label='close all leftovers')
            vf = one(VP, "SELECT release_type FROM version_plan_versions WHERE version_no='4.0.0' AND product_code='NB2'")
            ok(vf and vf['release_type'] == '完整发布', 'all leftovers closed but type=%s' % (vf or {}))
            relf = one(VP, "SELECT content FROM version_plan_releases WHERE version_no='4.0.0' AND product_code='NB2'")
            ok(relf and '按当前勾选判定：完整发布' in (relf.get('content') or ''),
               'release content did not refresh to full release after leftovers closed')
    except Exception as exc:
        failures.append('release leftover check crashed: %s' % exc)

    # 5) WBS 自动转测要用版本规划的提测日/发布日回填测试周期
    login_as('admin')
    try:
        with A.app.test_request_context('/'):
            import version_chain
            res = version_chain.create_version_transfer('4.4.0', 'GW2', 'admin', confirm=True)
        rd = res.get('round') or {}
        ok(rd.get('start_date') == '2027-02-25' and rd.get('end_date') == '2027-03-05',
           'WBS round dates not backfilled: %s' % rd)
    except Exception as exc:
        ok(False, 'WBS transfer failed: %s' % exc)


def test_v17815_new_flows():
    """v17.8.15 业务闭环：两段确认、结构化需求/缺陷、缺陷台账、用例弹窗。"""
    tr_cols = {x['name'] for x in rows(QT, 'PRAGMA table_info(qt_transfers)')}
    for col in ('dev_confirm_json', 'new_feature_note', 'regression_note'):
        ok(col in tr_cols, 'transfer column missing: %s' % col)
    df_cols = {x['name'] for x in rows(QT, 'PRAGMA table_info(qt_defects)')}
    for col in ('severity', 'priority', 'defect_type', 'assignee', 'environment',
                'found_version', 'reproduce_steps', 'expected_result', 'actual_result',
                'resolution', 'zentao_url', 'exec_id'):
        ok(col in df_cols, 'defect column missing: %s' % col)

    pg = page('/dept_testing/tasks/12?tab=transfer&rid=12', (200,), 'v17815 transfer page')
    if pg is not None:
        for token in ('研发侧确认：协议栈 / 物联网 / 平台侧修改边界', '协议栈', '物联网', '平台侧',
                      '新增设计', '回归缺陷 / 本迭代修复项', '被测文件（自动带出）'):
            ok(token in pg.text, 'transfer page token missing: %s' % token)
        ok('接收并执行</b>' not in pg.text, 'old third confirm step still rendered')

    pg = page('/dept_testing/tasks/12?tab=defects&rid=12', (200,), 'v17815 defect ledger')
    if pg is not None:
        for token in ('缺陷台账', '关联需求', '关联测试点', '关联用例', '所属版本', '执行结果', '禅道'):
            ok(token in pg.text, 'defect page token missing: %s' % token)
        ok('＋ 登记缺陷' in pg.text, 'defect add entry missing')
        ok(pg.text.count('<th') >= 9 and 'c-case' in pg.text,
           'task defect ledger lost nine-column case field')

    pg = page('/dept_testing/library?tab=baseline', (200,), 'v17815 asset modal')
    if pg is not None:
        ok('case-dialog' in pg.text and '＋ 新增用例' in pg.text, 'case dialog or add button missing')
        ok('不强制挂需求' in pg.text or '不要求和需求工单挂钩' in pg.text, 'case modal copy missing')

    # 研发确认门禁：只确认一个方向不能推进
    rid = one(QT, "SELECT id FROM qt_rounds WHERE campaign_id=12 ORDER BY id DESC LIMIT 1")['id']
    before = one(QT, 'SELECT confirm_status FROM qt_transfers WHERE round_id=?', (rid,))['confirm_status']
    login_as('chen.pm')
    post('/dept_testing/tasks/12/transfer/dev-confirm-direction', data={
        'direction': 'protocol', 'dev_protocol': '仅协议栈说明', 'dev_ok_protocol': '1'}, expected=(302,), label='v17815 dev gate partial')
    after = one(QT, 'SELECT confirm_status FROM qt_transfers WHERE round_id=?', (rid,))['confirm_status']
    ok(after == before, 'partial dev confirm advanced status: %s -> %s' % (before, after))


def test_pure_regression_flow():
    # v17.8.18：纯回归版本允许 0 条需求，但必须带基础用例并通过接测门禁。
    import io as _io
    c = conn(VP)
    cols = {r['name'] for r in c.execute('PRAGMA table_info(version_plan_versions)')}
    if 'regression_only' not in cols:
        c.execute('ALTER TABLE version_plan_versions ADD COLUMN regression_only INTEGER DEFAULT 0')
    if 'regression_reason' not in cols:
        c.execute('ALTER TABLE version_plan_versions ADD COLUMN regression_reason TEXT')
    now = '2026-12-09 15:05:00'
    c.execute('DELETE FROM version_plan_versions WHERE version_no=? AND product_code=?', ('9.9.9', 'NB2'))
    c.execute('''INSERT INTO version_plan_versions(version_no,vtype,product_code,freeze_date,test_date,release_date,
                 modules,status,frozen_at,regression_only,regression_reason,created_at,updated_at)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
              ('9.9.9', '迭代', 'NB2', '2026-12-01', '2026-12-05', '2026-12-20', '全模块', '开发中',
               now, 1, '纯回归：只做 4.0.0 全量回归，无新增需求', now, now))
    c.commit(); c.close()
    with A.app.app_context():
        snap = VC.version_snapshot('9.9.9', 'NB2')
    ok(snap.get('transfer_ready') is True, 'pure regression transfer not ready: %s' % snap.get('transfer_blocker'))
    ok(snap.get('regression_only') is True, 'pure regression flag not in snapshot')
    ok(len(snap.get('demands') or []) == 0, 'pure regression should have zero demands')
    login_as('zhang.pm')
    pg = page('/dept_testing/tasks/new?product=NB2&version=9.9.9', (200,), 'pure regression task preview')
    if pg is not None:
        ok('纯回归' in pg.text, 'pure regression marker missing in task preview')
    r = C.post('/dept_testing/tasks/new', data={
        'product': 'NB2', 'version': '9.9.9', 'software_version_code': 'NB2-999-PURE-001',
        'owner': 'admin', 'product_manager': '张产品', 'test_manager': '王测试',
        'plan_release_date': '2026-12-20', 'test_start_date': '2026-12-05', 'test_end_date': '2026-12-15',
        'description': '纯回归：验证 4.0.0 基线，无新增需求', 'new_features': '', 'regression_defects': '',
        'basic_features': '核心业务、升级回滚', 'focus_points': '全量回归', 'extra_items': '', 'file_note': '纯回归主包',
        'files': (_io.BytesIO(b'PURE-REGRESSION'), 'NB2_9.9.9_pure.zip'),
    }, follow_redirects=False)
    ok(r.status_code in (200, 302), 'pure regression task create status=%s' % r.status_code)
    loc = r.headers.get('Location') or ''
    cid = int(loc.split('/tasks/')[1].split('?')[0]) if '/tasks/' in loc else 0
    ok(cid > 0, 'pure regression task campaign not created: %s' % loc)
    rid = one(QT, 'SELECT id FROM qt_rounds WHERE campaign_id=? ORDER BY id DESC LIMIT 1', (cid,))['id']
    rnd = one(QT, 'SELECT pure_regression, pure_regression_reason FROM qt_rounds WHERE id=?', (rid,))
    ok(rnd and rnd['pure_regression'] == 1 and rnd['pure_regression_reason'], 'round pure regression flag missing')
    ok(one(QT, 'SELECT COUNT(*) n FROM qt_iter_cases WHERE round_id=?', (rid,))['n'] >= 1,
       'pure regression did not inherit baseline cases')
    # v17.8.20：三个方向必须先各指定一名不同的研发确认人，再由本人登录确认。
    login_as('zhang.pm')
    post('/dept_testing/tasks/%s/transfer/dev-confirm-direction' % cid, data={
        'direction': 'protocol', 'dev_protocol': '试图由产品负责人代确认', 'dev_ok_protocol': '1'},
        expected=(302,), label='pure dev blocked before assignees')
    tr_blocked = one(QT, 'SELECT confirm_status FROM qt_transfers WHERE round_id=?', (rid,))
    ok(tr_blocked and tr_blocked['confirm_status'] == '待研发确认',
       'pure product owner changed status before assignees: %s' % (tr_blocked or {}).get('confirm_status'))
    assignees = {'protocol': 'li.dev', 'iot': 'wu.dev', 'platform': 'zhao.dev'}
    post('/dept_testing/tasks/%s/transfer/save' % cid, data={
        'round_id': str(rid), 'software_version_code': 'NB2-999-PURE-001',
        'download_url': '', 'product_manager': '张产品', 'test_manager': '王测试',
        'focus_points': '全量回归', 'basic_features': '核心业务、升级回滚',
        'new_features': '', 'regression_defects': '', 'regression_present': '1',
        'dev_scope_present': '1', 'dev_owner_protocol': assignees['protocol'],
        'dev_owner_iot': assignees['iot'], 'dev_owner_platform': assignees['platform'],
        'dev_protocol': '协议栈：纯回归不改代码', 'dev_iot': '物联网：纯回归不改代码',
        'dev_platform': '平台侧：纯回归不改代码', 'extra_items': '',
    }, expected=(302,), label='pure transfer save assignees')
    for direction, label, user in (('protocol', '协议栈', 'li.dev'), ('iot', '物联网', 'wu.dev'),
                                   ('platform', '平台侧', 'zhao.dev')):
        login_as(user)
        post('/dept_testing/tasks/%s/transfer/dev-confirm-direction' % cid, data={
            'direction': direction, 'dev_%s' % direction: '%s：纯回归不改代码' % label,
            'dev_ok_%s' % direction: '1'}, expected=(302,), label='pure dev %s' % direction)
    login_as('admin')
    tr = one(QT, 'SELECT confirm_status FROM qt_transfers WHERE round_id=?', (rid,))
    ok(tr and tr['confirm_status'] == '待测试接收', 'pure dev confirm status=%s' % (tr or {}).get('confirm_status'))
    pg = page('/dept_testing/tasks/%s?tab=transfer&rid=%s' % (cid, rid), (200,), 'pure accept page')
    if pg is not None:
        ok('纯回归，允许 0 条' in pg.text, 'pure regression gate hint missing')
        ok('disabled title="先补齐接测核对项"' not in pg.text, 'pure accept still blocked')
    post('/dept_testing/tasks/%s/transfer/test-accept' % cid, data={'accept_check': '1'},
         expected=(302,), label='pure test accept')
    tr = one(QT, 'SELECT confirm_status, test_accept_by FROM qt_transfers WHERE round_id=?', (rid,))
    ok(tr and tr['confirm_status'] == '已接收', 'pure accept status=%s' % ((tr or {}).get('confirm_status')))


def test_wbs_consistency():
    """v17.8.19.0：WBS 父子进度、状态与编号一致性。"""
    login_as('admin')
    c = conn(B)
    now = '2026-12-09 10:00:00'
    c.execute("INSERT INTO wbs_projects(name,description,owner,start_date,end_date,status,"
              "created_at,updated_at,participants,approver,approval_status,project_type,created_by) "
              "VALUES('回归-WBS一致性','临时回归项目','admin','2026-12-01','2026-12-30','进行中',?,?,"
              "'','admin','已通过','研发项目','admin')", (now, now))
    pid = c.execute('SELECT last_insert_rowid()').fetchone()[0]
    ids = []
    c.execute("INSERT INTO wbs_tasks(project_id,wbs_code,parent_id,name,status,progress,approval_status) "
              "VALUES(?, '1', 0, '父任务', '未开始', 0, '已通过')", (pid,))
    parent = c.execute('SELECT last_insert_rowid()').fetchone()[0]
    for code, name in (('1.1', '子任务A'), ('1.2', '子任务B')):
        c.execute("INSERT INTO wbs_tasks(project_id,wbs_code,parent_id,name,status,progress,approval_status) "
                  "VALUES(?,?,?,?, '已完成', 100, '已通过')", (pid, code, parent, name))
        ids.append(c.execute('SELECT last_insert_rowid()').fetchone()[0])
    c.commit(); c.close()
    try:
        page('/wbs/%s' % pid, (200,), 'wbs consistency page')
        rows_now = rows(B, 'SELECT wbs_code,status,progress FROM wbs_tasks WHERE project_id=? ORDER BY id', (pid,))
        ok(rows_now[0]['status'] == '已完成' and rows_now[0]['progress'] == 100,
           'WBS parent not rolled up to 100: %s' % rows_now)
        r = C.post('/wbs/task/%s/inline' % ids[0], json={'field': 'progress', 'value': 55})
        ok(r.status_code == 200, 'WBS inline progress status=%s' % r.status_code)
        child = one(B, 'SELECT status,progress FROM wbs_tasks WHERE id=?', (ids[0],))
        parent_row = one(B, 'SELECT status,progress FROM wbs_tasks WHERE id=?', (parent,))
        ok(child['status'] == '进行中' and child['progress'] == 55,
           'WBS completed child drag to 55 not downgraded: %s' % child)
        ok(parent_row['status'] == '进行中' and parent_row['progress'] == 78,
           'WBS parent not recomputed after child drag: %s' % parent_row)
        # 未开始任务拖进度：不能把进度丢掉继续显示未开始 0
        c = conn(B)
        c.execute("UPDATE wbs_tasks SET status='未开始',progress=0 WHERE id=?", (ids[0],))
        c.commit(); c.close()
        r = C.post('/wbs/task/%s/inline' % ids[0], json={'field': 'progress', 'value': 55})
        ok(r.status_code == 200, 'WBS unstarted progress inline status=%s' % r.status_code)
        child = one(B, 'SELECT status,progress FROM wbs_tasks WHERE id=?', (ids[0],))
        ok(child['status'] == '进行中' and child['progress'] == 55,
           'WBS unstarted drag did not become in-progress 55: %s' % child)
        # 历史脏数据：已完成 55，打开页面应降为进行中 55，不能偷偷补成 100
        c = conn(B)
        c.execute("UPDATE wbs_tasks SET status='已完成',progress=55 WHERE id=?", (ids[0],))
        c.commit(); c.close()
        page('/wbs/%s' % pid, (200,), 'wbs legacy normalize page')
        child = one(B, 'SELECT status,progress FROM wbs_tasks WHERE id=?', (ids[0],))
        ok(child['status'] == '进行中' and child['progress'] == 55,
           'WBS legacy completed 55 not normalized to in-progress: %s' % child)
        # 编号跳号：1、1.1、1.2 后再加根级 4，页面应提示，整理后恢复连续
        c = conn(B)
        c.execute("INSERT INTO wbs_tasks(project_id,wbs_code,parent_id,name,status,progress,approval_status) "
                  "VALUES(?, '4', 0, '跳号任务', '未开始', 0, '已通过')", (pid,))
        c.commit(); c.close()
        pg = page('/wbs/%s' % pid, (200,), 'wbs gap page')
        if pg is not None:
            ok('检测到 WBS 编号或父子关系需要整理' in pg.get_data(as_text=True), 'WBS gap banner missing')
        post('/wbs/%s/compact-codes' % pid, expected=(302,), label='WBS compact codes')
        roots = rows(B, 'SELECT wbs_code,parent_id FROM wbs_tasks WHERE project_id=? AND parent_id=0 ORDER BY id', (pid,))
        ok([x['wbs_code'] for x in roots] == ['1', '2'], 'WBS compact roots=%s' % roots)
        pg = page('/wbs/%s' % pid, (200,), 'wbs gap gone page')
        if pg is not None:
            ok('检测到 WBS 编号或父子关系需要整理' not in pg.get_data(as_text=True), 'WBS gap banner still shown')
    finally:
        c = conn(B)
        c.execute('DELETE FROM wbs_tasks WHERE project_id=?', (pid,))
        c.execute('DELETE FROM wbs_projects WHERE id=?', (pid,))
        c.commit(); c.close()


def test_v17820_chain_entry():
    """v17.8.20：产品/版本选择后的测试范围与转测单默认值必须自动同步。"""
    login()
    snap_plan = None
    snap_pub = None
    with A.app.app_context():
        snap_plan = VC.version_snapshot('5.2.0', 'NB3')
        snap_pub = VC.version_snapshot('5.0.0', 'NB3')
    ok(snap_plan.get('transfer_ready') is False, 'planning version should not be transfer-ready')
    ok('规划中' in (snap_plan.get('transfer_blocker') or ''), 'planning blocker=%s' % snap_plan.get('transfer_blocker'))
    ok(snap_pub.get('transfer_ready') is False, 'published version should not be transfer-ready')
    ok('已发布' in (snap_pub.get('transfer_blocker') or ''), 'published blocker=%s' % snap_pub.get('transfer_blocker'))

    # 空 GET 参数模拟浏览器自动预览：不能被空值覆盖，必须带出版本规划默认值。
    qs = ('/dept_testing/tasks/new?product=NB2&version=3.9.0&owner=&software_version_code=&'
          'test_start_date=&test_end_date=&product_manager=&test_manager=&download_url=&'
          'focus_points=&basic_features=&new_features=&regression_defects=&extra_items=')
    pg = page(qs, (200,), 'chain task prefill')
    if pg is not None:
        html = pg.get_data(as_text=True)
        ok('value="3.9.0"' in html, 'task prefill missing software code')
        ok('value="张产品"' in html, 'task prefill missing product manager')
        ok('value="王测试"' in html, 'task prefill missing test manager')
        ok('2027-03-15' in html and '2027-03-22' in html, 'task prefill missing test period')
        ok('选择产品和版本后，这里显示需求' not in html, 'task scope still empty after version selected')
        ok('NB2-REQ-049' in html and 'NB2-REQ-053' in html, 'task scope demand list missing')

    pg2 = page('/wbs/version-delivery?product=NB3&version=5.2.0', (200,), 'chain wbs status')
    if pg2 is not None:
        body = pg2.get_data(as_text=True)
        ok('版本状态不可转测' in body or '规划中' in body, 'WBS transfer status copy missing')

    # 跨产品同版本号：空 version_product 的历史需求只在自身产品匹配时才计入。
    c = conn(DEM)
    tmp_no = 'Z-V17820-CROSS'
    c.execute("DELETE FROM demand_order_orders WHERE no=?", (tmp_no,))
    c.execute("INSERT INTO demand_order_orders(no,title,product_code,version_no,version_product,status,created_at,updated_at) "
              "VALUES(?,?,?,?,?,'进行中','2026-12-09 10:00:00','2026-12-09 10:00:00')",
              (tmp_no, '跨产品串台临时需求', 'OTHER', '3.9.0', '',))
    c.commit(); c.close()
    with A.app.app_context():
        got = VC.demands_of_version('3.9.0', 'NB2')
    ok(all(x['no'] != tmp_no for x in got), 'cross-product blank version_product leaked into NB2')
    c = conn(DEM)
    c.execute("DELETE FROM demand_order_orders WHERE no=?", (tmp_no,))
    c.commit(); c.close()


def test_v178286_defect_task_filter_and_locked_form():
    """v17.8.28.6：锁定方案不再显示新增用例窗口；缺陷可按测试任务筛选并改状态。"""
    cand = one(DEM, "SELECT id,no FROM demand_order_orders WHERE COALESCE(test_plan_locked_at,'')!='' "
                     "AND status='方案已定' ORDER BY id DESC LIMIT 1")
    if cand:
        pg = page('/demand_orders/%s?tab=test_design' % cand['id'], (200,), 'locked test-plan form hidden')
        if pg is not None:
            html = pg.get_data(as_text=True)
            ok('新增测试用例' not in html and 'id="case-form"' not in html,
               'locked test plan still renders case form')
            ok('测试方案已锁定' in html, 'locked test plan notice missing')

    camp = one(QT, 'SELECT campaign_id, COUNT(*) c FROM qt_defects GROUP BY campaign_id ORDER BY c DESC LIMIT 1')
    if camp:
        cid = camp['campaign_id']
        total = camp['c']
        all_status = [r['status'] for r in rows(QT, 'SELECT DISTINCT status FROM qt_defects '
                                                       'WHERE COALESCE(status,"")<>""')]
        pg = page('/dept_testing/defects', (200,), 'defect status dictionary coverage')
        html_all = pg.get_data(as_text=True) if pg is not None else ''
        for st in all_status:
            ok('<option value="%s"' % st in html_all,
               'defect status %s missing from inline dropdown' % st)
        pg = page('/dept_testing/defects?campaign=%s' % cid, (200,), 'defect task filter')
        html = pg.get_data(as_text=True) if pg is not None else ''
        ok('全部测试任务' in html and '关联测试点' not in html and '所属版本' in html
           and '执行结果' in html and '禅道' in html and '缺陷状态' in html,
           'classic defect columns/filter wrong (test point should be removed)')
        ok('复现步骤' in html and '预期结果' in html and '实际结果' in html,
           'reproduce/expected/actual fields missing')
        ok(html.count('class="bug-row"') == total,
           'task filter row count=%s expected=%s' % (html.count('class="bug-row"'), total))
        xr = C.get('/dept_testing/bugs/export?campaign=%s' % cid)
        ok(xr.status_code == 200 and 'spreadsheetml' in (xr.mimetype or ''),
           'defect export failed: %s %s' % (xr.status_code, xr.mimetype))
        triage_n = one(QT, 'SELECT COUNT(*) c FROM qt_defects WHERE status=?', ('待定位',))['c']
        tr = C.get('/dept_testing/defects', query_string={'status': '待定位'})
        ok(tr.status_code == 200 and tr.get_data(as_text=True).count('class="bug-row"') == triage_n,
           '待定位 status filter count mismatch (expected %s)' % triage_n)
        tr = C.get('/dept_testing/bugs/export', query_string={'status': '待定位'})
        ok(tr.status_code == 200 and 'spreadsheetml' in (tr.mimetype or ''),
           '待定位 status export failed: %s %s' % (tr.status_code, tr.mimetype))
        ok('bug-status-form' in html, 'inline defect status control missing')
        ok('col class="c-case"' in html and 'col.c-case{display:none' not in html,
           'defect list hides 关联用例 column at narrow width')
        ok('缺陷管理' in html and '＋ 登记缺陷' in html, 'defect management title/add button missing')
        pg = page('/dept_testing/defects/new', (200,), 'independent defect form')
        ok(pg is not None and '不关联测试任务' in pg.get_data(as_text=True)
           and '缺陷描述' in pg.get_data(as_text=True), 'independent defect form missing')
        desc = '回归独立缺陷-' + uuid.uuid4().hex[:8]
        r = C.post('/dept_testing/defects/new', data={
            'description': desc, 'campaign_id': '0', 'severity': '一般', 'priority': 'P2',
            'defect_type': '功能', 'status': '待定位', 'assignee': '系统管理员',
            'environment': '客户现场', 'found_version': '1.0.0', 'bug_no': '',
            'zentao_url': '', 'reproduce_steps': '1. 打开页面',
            'expected_result': '正常显示', 'actual_result': '文案重叠',
            'zentao_url': 'https://zentao.example/BUG-1',
        }, follow_redirects=False)
        ok(r.status_code == 302, 'independent defect create status=%s' % r.status_code)
        nd = one(QT, 'SELECT * FROM qt_defects WHERE description=?', (desc,))
        ok(bool(nd) and int(nd['campaign_id'] or 0) == 0 and (nd['bug_no'] or '').startswith('BUG-'),
           'independent defect not persisted correctly: %s' % nd)
        if nd:
            pg = page('/dept_testing/defects?highlight=%s' % nd['id'], (200,), 'independent defect zentao link')
            if pg is not None:
                h = pg.get_data(as_text=True)
                ok('https://zentao.example/BUG-1' in h and '查看' in h, 'zentao link missing from defect row')
                ok('/dept_testing/defects/%s/edit' % nd['id'] in h,
                   'independent defect edit entry missing from row')
            pg = page('/dept_testing/defects/%s/edit' % nd['id'], (200,), 'independent defect edit page')
            ok(pg is not None and '编辑独立缺陷' in pg.get_data(as_text=True),
               'independent defect edit page missing')
            post('/dept_testing/defects/%s/status' % nd['id'], {'status': '修复中'}, (302,),
                 'independent defect status update')
            now = one(QT, 'SELECT status FROM qt_defects WHERE id=?', (nd['id'],))
            ok(now and now['status'] == '修复中',
               'independent defect status not persisted: %s' % now)
            con = conn(QT)
            con.execute('DELETE FROM qt_defects WHERE id=?', (nd['id'],))
            con.commit()
            con.close()
        pg = page('/dept_testing/defects?campaign=0', (200,), 'independent defect filter')
        ok(pg is not None and '独立缺陷（未关联测试任务）' in pg.get_data(as_text=True),
           'independent defect filter missing')
        pg = page('/dept_testing/defects?campaign=999999', (200,), 'defect empty task filter')
        html0 = pg.get_data(as_text=True) if pg is not None else ''
        ok('没有符合条件的缺陷' in html0 and 'class="bug-row"' not in html0,
           'empty task filter still shows defects')
        pgp = page('/admin/plugins', (200,), 'plugin table integrity warning')
        ok(pgp is not None and '未走平台统一建表入口' not in pgp.get_data(as_text=True),
           'plugin management still reports unregistered platform tables')

        d = one(QT, 'SELECT * FROM qt_defects WHERE campaign_id=? ORDER BY id LIMIT 1', (cid,))
        if d:
            old = d['status'] or '待修复'
            new = '待修复' if old != '待修复' else '待验证'
            post('/dept_testing/defects/%s/status' % d['id'], {'status': new}, (302,),
                 'defect status update')
            now = one(QT, 'SELECT status FROM qt_defects WHERE id=?', (d['id'],))
            ok(now and now['status'] == new, 'defect status not persisted: %s -> %s' % (old, now))
            post('/dept_testing/defects/%s/status' % d['id'], {'status': old}, (302,),
                 'defect status restore')

        d2 = one(QT, 'SELECT * FROM qt_defects WHERE status=? ORDER BY id LIMIT 1', ('待定位',))
        if d2:
            post('/dept_testing/defects/%s/status' % d2['id'], {'status': '待修复'}, (302,),
                 '待定位 status accepted')
            now2 = one(QT, 'SELECT status FROM qt_defects WHERE id=?', (d2['id'],))
            ok(now2 and now2['status'] == '待修复', '待定位 status rejected or not persisted: %s' % now2)
            post('/dept_testing/defects/%s/status' % d2['id'], {'status': '待定位'}, (302,),
                 '待定位 status restore')

        # 普通用户不能跨任务修改别人负责的缺陷状态（管理员之外的权限边界）。
        guest = one(B, 'SELECT username FROM users WHERE username=?', ('guest.qa',))
        if guest:
            d3 = one(QT, 'SELECT * FROM qt_defects WHERE campaign_id=? ORDER BY id LIMIT 1', (cid,))
            if d3:
                before = one(QT, 'SELECT status FROM qt_defects WHERE id=?', (d3['id'],))['status']
                bad = '待修复' if before != '待修复' else '待验证'
                C.get('/logout')
                C.post('/login', data={'username': 'guest.qa', 'password': '123456'},
                       follow_redirects=True)
                post('/dept_testing/defects/%s/status' % d3['id'], {'status': bad}, (302,),
                     'cross-task defect status blocked')
                after = one(QT, 'SELECT status FROM qt_defects WHERE id=?', (d3['id'],))['status']
                ok(after == before, 'ordinary user changed another task defect: %s -> %s' % (before, after))
                C.get('/logout')
                login()


def test_v17828_registration():
    """v17.8.28.5：自助注册只落申请，系统管理员审批通过后才进入用户表。"""
    uname = 'reg.check01'
    C.get('/logout')
    pg = page('/login', (200,), 'login no footnote')
    if pg is not None:
        html = pg.get_data(as_text=True)
        ok('账号由管理员分配' not in html and '同一账号只允许一台设备登录' not in html
           and '注册账号' in html, 'login footnote/link state wrong')
    pg = page('/register', (200,), 'register page')
    ok(pg is not None and '提交注册申请' in pg.get_data(as_text=True), 'register page missing form')
    r = post('/register', {'username': uname, 'display_name': '回归注册', 'password': 'abc123'},
             (302,), 'register submit')
    reg = one(B, 'SELECT * FROM user_registrations WHERE username=?', (uname,))
    ok(reg is not None and reg['status'] == '待审批' and reg['password_hash']
       and one(B, 'SELECT COUNT(*) c FROM users WHERE username=?', (uname,))['c'] == 0,
       'registration not pending-only: %s' % reg)
    r = post('/register', {'username': uname.upper(), 'display_name': '重复', 'password': 'abc123'},
             (200,), 'register duplicate')
    ok(r is not None and '已有注册申请' in r.get_data(as_text=True), 'duplicate registration not blocked')
    r = C.post('/login', data={'username': uname, 'password': 'abc123'}, follow_redirects=True)
    ok('用户名或密码错误' in r.get_data(as_text=True), 'pending registration can login')
    login()
    pg = page('/admin/users', (200,), 'admin pending registration')
    ok(pg is not None and uname in pg.get_data(as_text=True) and '待审批注册' in pg.get_data(as_text=True),
       'pending registration not shown in user management')
    post('/admin/users/registrations/%s/approve' % reg['id'], expected=(302,), label='approve registration')
    usr = one(B, 'SELECT * FROM users WHERE username=?', (uname,))
    reg2 = one(B, 'SELECT status,password_hash,reviewed_by FROM user_registrations WHERE id=?', (reg['id'],))
    ok(usr is not None and usr['role'] == 'user' and usr['is_active'] == 1
       and reg2['status'] == '已通过' and not reg2['password_hash'], 'approval create/clear wrong: %s %s' % (usr, reg2))
    C.get('/logout')
    r = C.post('/login', data={'username': uname, 'password': 'abc123'}, follow_redirects=True)
    ok(r.status_code == 200 and '工作台' in r.get_data(as_text=True), 'approved account cannot login')
    C.get('/logout')
    login()
    c = conn(B)
    c.execute('DELETE FROM users WHERE username=?', (uname,))
    c.execute('DELETE FROM user_registrations WHERE username=?', (uname,))
    c.commit(); c.close()


def main():
    with A.app.app_context():
        from db_migrations import run_migrations
        run_migrations()
    login()
    test_counts_and_integrity()
    test_pages()
    test_asset_edit()
    test_iteration_change_fields()
    create_task_e2e()
    test_v17815_new_flows()
    test_new_guards_and_release()
    test_pure_regression_flow()
    test_wbs_consistency()
    test_v17820_chain_entry()
    test_v178286_defect_task_filter_and_locked_form()
    test_v17828_registration()
    print('\nCHECKS=%d FAILURES=%d' % (checks, len(failures)))
    if failures:
        for f in failures[:80]:
            print('FAIL', f)
        return 1
    print('REGRESSION_OK')
    return 0


if __name__ == '__main__':
    sys.exit(main())
