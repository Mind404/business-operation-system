# -*- coding: utf-8 -*-
"""v17.8.12.1 全场景回归：页面、数据口径、文件、双确认与任务闭环。

用法：
    python scripts/regression_v17813.py <app 目录>

脚本不启动端口，使用 Flask test client；对每个核心页面做 200/302 校验，
并直接读取 SQLite 校验跨插件数据口径。发现非 2xx 或口径不一致会以非 0 退出。
"""
import io
import os
import re
import sqlite3
import sys
import traceback

APP_DIR = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else '.')
sys.path.insert(0, APP_DIR)
os.chdir(APP_DIR)

import app as A  # noqa: E402
A.app.config['TESTING'] = True
A.app.config['PROPAGATE_EXCEPTIONS'] = False
C = A.app.test_client()

QT = os.path.join(APP_DIR, 'data', 'quality_testing.db')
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
        ('/healthz', 200), ('/quality_testing/home', 200), ('/quality_testing/', 200),
        ('/quality_testing/tasks', 200), ('/quality_testing/tasks/new', 200),
        ('/quality_testing/tasks/new?product=NB2&version=4.0.0', 200),
        ('/quality_testing/assets', 200), ('/quality_testing/assets?tab=suites', 200),
        ('/quality_testing/assets?tab=baseline&page=3', 200),
        ('/quality_testing/defects', 200), ('/quality_testing/defects?status=已关闭', 200),
        ('/quality_testing/bugs', 200), ('/quality_testing/analytics', 200),
        ('/quality_testing/library', 200), ('/quality_testing/library/trace', 200),
        ('/quality_testing/settings', 200), ('/quality_testing/whitepaper', 200),
        ('/quality_testing/tasks/%s?tab=transfer&rid=%s' % (first_camp, first_round), 200),
        ('/quality_testing/tasks/%s?tab=scope&rid=%s' % (first_camp, first_round), 200),
        ('/quality_testing/tasks/%s?tab=exec&rid=%s' % (first_camp, first_round), 200),
        ('/quality_testing/tasks/%s?tab=defects&rid=%s' % (first_camp, first_round), 200),
        ('/quality_testing/tasks/%s?tab=report&rid=%s' % (first_camp, first_round), 200),
        ('/quality_testing/rounds/%s' % first_round, 200),
        ('/quality_testing/rounds/%s/report.html' % first_round, 200),
        ('/quality_testing/batch/%s' % one(QT, 'SELECT id FROM dt_batches WHERE round_id=?', (first_round,))['id'], 200),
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
    for path in ['/quality_testing/campaigns', '/quality_testing/rounds/%s' % first_round]:
        page(path, (200,))
    page('/quality_testing/campaigns/new', (405,))
    post('/quality_testing/campaigns/new', expected=(302,), label='old campaign create post')
    # 全部任务五页签
    for c in rows(QT, 'SELECT c.id, r.id rid FROM qt_campaigns c JOIN qt_rounds r ON r.campaign_id=c.id'):
        for tab in ('transfer', 'scope', 'exec', 'defects', 'report'):
            page('/quality_testing/tasks/%s?tab=%s&rid=%s' % (c['id'], tab, c['rid']), (200,))
        page('/quality_testing/campaigns/%s/trace' % c['id'], (200,), 'trace %s' % c['id'])
    # 全部版本、需求、WBS 项目与批次
    for v in rows(VP, 'SELECT version_no FROM version_plan_versions ORDER BY id'):
        page('/version_plan/versions/%s' % v['version_no'], (200,), 'version %s' % v['version_no'])
    for d in rows(DEM, 'SELECT id FROM demand_order_orders ORDER BY id LIMIT 80'):
        page('/demand_orders/%s' % d['id'], (200,), 'demand %s' % d['id'])
    for w in rows(B, 'SELECT id FROM wbs_projects ORDER BY id'):
        page('/wbs/%s' % w['id'], (200,), 'wbs %s' % w['id'])
    for b in rows(QT, 'SELECT id FROM dt_batches ORDER BY id'):
        page('/quality_testing/batch/%s' % b['id'], (200,), 'batch %s' % b['id'])
    # 文件下载
    for a in rows(QT, 'SELECT id, stored_name, campaign_id, round_id FROM qt_artifacts LIMIT 40'):
        page('/quality_testing/artifacts/%s/download' % a['id'], (200,), 'artifact %s' % a['id'])
    # 缺陷全部可打开详情
    for d in rows(QT, 'SELECT id, campaign_id FROM qt_defects LIMIT 50'):
        page('/quality_testing/tasks/%s/defects/%s/edit' % (d['campaign_id'], d['id']), (200,), 'defect %s' % d['id'])


def test_asset_edit():
    """基础用例可新增、可停用再启用，验证可编辑闭环。"""
    base = one(QT, "SELECT id, status FROM qt_cases WHERE case_kind='baseline' AND status='active' ORDER BY id LIMIT 1")
    if not base:
        ok(False, 'no active baseline case for edit test')
        return
    before = one(QT, 'SELECT COUNT(*) c FROM qt_cases WHERE case_kind="baseline"')['c']
    post('/quality_testing/assets/baseline/%s/toggle' % base['id'], expected=(302,), label='baseline disable')
    after = one(QT, 'SELECT status FROM qt_cases WHERE id=?', (base['id'],))
    ok(after['status'] == 'disabled', 'baseline toggle disable failed: %s' % after)
    post('/quality_testing/assets/baseline/%s/toggle' % base['id'], expected=(302,), label='baseline enable')
    ok(one(QT, 'SELECT status FROM qt_cases WHERE id=?', (base['id'],))['status'] == 'active',
       'baseline toggle enable failed')

    payload = {
        'title': '回归新增基础用例 · 冒烟检查', 'priority': '中', 'case_type': '手动',
        'test_env': '内场', 'product_code': 'NB2', 'module': '全模块', 'maintainer': 'admin',
        'status': 'active', 'design_method': '回归断言',
        'precondition': '基线包已烧录', 'steps': '1. 上电；2. 检查业务；3. 查看日志',
        'expected': '业务正常、日志完整',
    }
    post('/quality_testing/assets/baseline/save', data=payload, expected=(302,), label='baseline create')
    ok(one(QT, 'SELECT COUNT(*) c FROM qt_cases WHERE case_kind="baseline"')['c'] == before + 1,
       'baseline create count mismatch')


def create_task_e2e():
    """在 NB2 4.0.0 上跑一次真实创建、双确认、执行、缺陷、完成。"""
    product, version = 'NB2', '4.0.0'
    before = one(QT, 'SELECT COUNT(*) c FROM qt_campaigns')['c']
    r = page('/quality_testing/tasks/new?product=%s&version=%s' % (product, version), (200,), 'new preview')
    if r is not None:
        text = r.get_data(as_text=True)
        ok('4.0.0' in text and '已有测试任务' not in text, 'new preview did not show ready version')

    data = {
        'product': product, 'version': version,
        'software_version_code': 'NB2-400-REG-001',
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
    rr = post('/quality_testing/tasks/new', data=data, expected=(302,), label='create task')
    if rr is None:
        return
    loc = rr.headers.get('Location', '')
    ok('/quality_testing/tasks/' in loc, 'create task did not redirect to task: %s' % loc)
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
    payload2['software_version_code'] = 'NB2-400-REG-002'
    rr2 = post('/quality_testing/tasks/new', data=payload2, expected=(302,), label='duplicate create')
    ok(one(QT, 'SELECT COUNT(*) c FROM qt_campaigns')['c'] == after, 'duplicate create added a campaign')

    # 双确认：先验证门禁，缺物联网/平台侧时不能推进
    post('/quality_testing/tasks/%s/transfer/dev-confirm' % cid, data={
        'dev_protocol': '只填协议栈', 'dev_ok_protocol': '1',
    }, expected=(302,), label='dev confirm gate')
    tr = one(QT, 'SELECT * FROM qt_transfers WHERE round_id=?', (rid,))
    ok(tr['confirm_status'] == '待研发确认', 'partial dev confirm advanced status=%s' % tr['confirm_status'])
    # 研发必须按协议栈/物联网/平台侧三个方向填写边界并逐项勾选
    post('/quality_testing/tasks/%s/transfer/dev-confirm' % cid, data={
        'dev_protocol': '协议栈：仅改重连状态机，不改报文格式',
        'dev_iot': '物联网：仅调整重传阈值，不改射频参数',
        'dev_platform': '平台侧：仅新增回滚入口，不改升级主流程',
        'dev_ok_protocol': '1', 'dev_ok_iot': '1', 'dev_ok_platform': '1',
    }, expected=(302,), label='dev confirm')
    tr = one(QT, 'SELECT * FROM qt_transfers WHERE round_id=?', (rid,))
    ok(tr['confirm_status'] == '待测试接收', 'dev confirm status=%s' % tr['confirm_status'])
    post('/quality_testing/tasks/%s/transfer/test-accept' % cid, data={'accept_check': '1'}, expected=(302,), label='test accept')
    tr = one(QT, 'SELECT * FROM qt_transfers WHERE round_id=?', (rid,))
    ok(tr['confirm_status'] == '已接收', 'test accept status=%s' % tr['confirm_status'])

    # 新任务的版本没有预先做定制用例时，从测试范围带入基础回归套件
    suite = one(QT, "SELECT id FROM qt_case_suites WHERE product_code='NB2' AND status='active' ORDER BY id LIMIT 1")
    if suite:
        post('/quality_testing/tasks/%s/scope/suite' % cid, data={'suite_id': suite['id']},
             expected=(302,), label='scope suite')
    cases = rows(QT, 'SELECT case_id FROM qt_iter_cases WHERE round_id=? ORDER BY case_id', (rid,))
    ok(len(cases) >= 8, 'new task scope too small=%s' % len(cases))
    for x in cases:
        post('/quality_testing/tasks/%s/exec/save' % cid,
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
    post('/quality_testing/tasks/%s/defects/add' % cid, data=d, expected=(302,), label='defect add')
    defect = one(QT, 'SELECT * FROM qt_defects WHERE campaign_id=? ORDER BY id DESC LIMIT 1', (cid,))
    ok(defect and defect['severity'] == '严重' and defect['expected_result'] == '30s 内恢复',
       'new defect fields missing: %s' % defect)

    post('/quality_testing/tasks/%s/complete' % cid, data={'conclusion': '通过'}, expected=(302,), label='complete')
    rd = one(QT, 'SELECT * FROM qt_rounds WHERE id=?', (rid,))
    ok(rd and rd['status'] == '已完成', 'round not completed: %s' % rd)
    tr = one(QT, 'SELECT * FROM qt_transfers WHERE round_id=?', (rid,))
    ok(tr['confirm_status'] == '已完成', 'completed transfer status=%s' % tr['confirm_status'])
    page('/quality_testing/rounds/%s/report.html' % rid, (200,), 'new report')


def test_iteration_change_fields():
    """迭代必须能写修改点、挂修复缺陷，并把缺陷带进转测单与测试范围。"""
    cid = 5  # CM5 2.0.0，演示库固定任务
    camp = one(QT, 'SELECT * FROM qt_campaigns WHERE id=?', (cid,))
    ok(camp and camp['target_version'] == '2.0.0', 'iteration seed campaign missing')
    before = one(QT, 'SELECT COUNT(*) c FROM qt_rounds WHERE campaign_id=?', (cid,))['c']
    rr = post('/quality_testing/campaigns/%s/rounds/new' % cid,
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

    pg = page('/quality_testing/tasks/%s?tab=transfer&rid=%s' % (cid, rid), (200,), 'iteration fields page')
    if pg is not None:
        ok('本迭代修改点' in pg.text and 'BUG-0008' in pg.text, 'iteration fields not rendered')
    post('/quality_testing/tasks/%s/transfer/save' % cid,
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
    rr2 = post('/quality_testing/campaigns/%s/rounds/new' % cid,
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
        post('/quality_testing/tasks/4/scope/cases?rid=4', data={'case_ids': str(case['id'])},
             expected=(302,), label='product owner cannot change scope')
    after_scope = one(QT, 'SELECT COUNT(*) c FROM qt_iter_cases WHERE round_id=4')['c']
    ok(after_scope == before_scope, 'product owner changed test scope: %s -> %s' % (before_scope, after_scope))

    # 1) 非产品负责人不能建任务（GET 只读，POST 被拦）
    before = one(QT, "SELECT COUNT(*) c FROM qt_campaigns WHERE target_version='4.4.0'")['c']
    login_as('wang.qa')
    post('/quality_testing/tasks/new', data={
        'product': 'GW2', 'version': '4.4.0', 'owner': 'wang.qa',
        'test_start_date': '2027-02-25', 'test_end_date': '2027-03-05',
        'software_version_code': 'GW2-REG-NOT-ALLOWED'}, expected=(302,), label='tester cannot create task')
    after = one(QT, "SELECT COUNT(*) c FROM qt_campaigns WHERE target_version='4.4.0'")['c']
    ok(after == before, 'tester created a task despite product-owner guard')

    # 2) 测试负责人不能填一个不存在的人，避免任务没人能接测
    login_as('admin')
    post('/quality_testing/tasks/new', data={
        'product': 'GW2', 'version': '4.4.0', 'owner': '查无此人',
        'test_start_date': '2027-02-25', 'test_end_date': '2027-03-05',
        'software_version_code': 'GW2-REG-BAD-OWNER'}, expected=(200, 302), label='invalid owner blocked')
    after = one(QT, "SELECT COUNT(*) c FROM qt_campaigns WHERE target_version='4.4.0'")['c']
    ok(after == before, 'invalid test owner still created a task')

    # 3) 待测试接收阶段，测试负责人可以把包退回研发修改
    login_as('wang.qa')
    post('/quality_testing/tasks/11/transfer/reopen?rid=11', data={
        'reason': '回归：转测包版本号与转测单不一致'}, expected=(302,), label='reopen before accept')
    tr = one(QT, 'SELECT confirm_status FROM qt_transfers WHERE round_id=11')
    ok(tr and tr['confirm_status'] == '待研发确认', 'reopen before accept status=%s' % (tr or {}))

    # 4) 测试侧提交发布审批，产品负责人只勾部分需求/缺陷 → 有条件发布
    login_as('admin')
    post('/version_plan/versions/4.0.0/release?product=NB2', data={
        'content': 'NB2 4.0.0 回归发布说明：温度分级降频、运营商配置自适应、出厂参数校验。',
        'rollback_plan': '回滚到 3.6.0，保留旧配置包。'}, expected=(302,), label='release note')
    post('/version_plan/versions/4.0.0/release/submit?product=NB2', data={
        'note': '部门测试批次已完成，提交发布审批'}, expected=(302,), label='release submit')
    v = one(VP, "SELECT status, release_reviewer FROM version_plan_versions WHERE version_no='4.0.0' AND product_code='NB2'")
    ok(v and v['status'] == '待发布评审', 'release submit status=%s' % (v or {}))
    demand = one(DEM, "SELECT id FROM demand_order_orders WHERE version_no='4.0.0' ORDER BY id LIMIT 1")
    login_as('zhang.pm')
    post('/version_plan/versions/4.0.0/release/review?product=NB2', data={
        'result': 'pass', 'note': '一条需求先随版本关闭，其余遗留到下个迭代；缺陷留待修复。',
        'demand_closed': str(demand['id']) if demand else ''}, expected=(302,), label='conditional release review')
    v = one(VP, "SELECT status, release_type, release_confirm_json FROM version_plan_versions WHERE version_no='4.0.0' AND product_code='NB2'")
    ok(v and v['status'] == '已发布', 'release review status=%s' % (v or {}))
    ok(v and v['release_type'] == '有条件发布', 'partial closure should be conditional: %s' % (v or {}))
    ok(v and '"open_defect_ids"' in (v.get('release_confirm_json') or ''), 'release confirm json missing open defects')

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

    pg = page('/quality_testing/tasks/12?tab=transfer&rid=12', (200,), 'v17815 transfer page')
    if pg is not None:
        for token in ('研发侧确认：协议栈 / 物联网 / 平台侧修改边界', '协议栈', '物联网', '平台侧',
                      '新增设计', '回归缺陷 / 本迭代修复项', '被测文件（自动带出）'):
            ok(token in pg.text, 'transfer page token missing: %s' % token)
        ok('接收并执行</b>' not in pg.text, 'old third confirm step still rendered')

    pg = page('/quality_testing/tasks/12?tab=defects&rid=12', (200,), 'v17815 defect ledger')
    if pg is not None:
        for token in ('缺陷台账', '关联需求', '关联测试点', '关联用例', '所属版本', '执行结果', '禅道'):
            ok(token in pg.text, 'defect page token missing: %s' % token)
        ok('＋ 登记缺陷' in pg.text, 'defect add entry missing')

    pg = page('/quality_testing/library?tab=baseline', (200,), 'v17815 asset modal')
    if pg is not None:
        ok('case-dialog' in pg.text and '＋ 新增用例' in pg.text, 'case dialog or add button missing')
        ok('不强制挂需求' in pg.text or '不要求和需求工单挂钩' in pg.text, 'case modal copy missing')

    # 研发确认门禁：只填一个方向不能推进
    rid = one(QT, "SELECT id FROM qt_rounds WHERE campaign_id=12 ORDER BY id DESC LIMIT 1")['id']
    before = one(QT, 'SELECT confirm_status FROM qt_transfers WHERE round_id=?', (rid,))['confirm_status']
    post('/quality_testing/tasks/12/transfer/dev-confirm', data={
        'dev_protocol': '仅协议栈说明', 'dev_ok_protocol': '1'}, expected=(302,), label='v17815 dev gate partial')
    after = one(QT, 'SELECT confirm_status FROM qt_transfers WHERE round_id=?', (rid,))['confirm_status']
    ok(after == before, 'partial dev confirm advanced status: %s -> %s' % (before, after))


def main():
    login()
    test_counts_and_integrity()
    test_pages()
    test_asset_edit()
    test_iteration_change_fields()
    create_task_e2e()
    test_v17815_new_flows()
    test_new_guards_and_release()
    print('\nCHECKS=%d FAILURES=%d' % (checks, len(failures)))
    if failures:
        for f in failures[:80]:
            print('FAIL', f)
        return 1
    print('REGRESSION_OK')
    return 0


if __name__ == '__main__':
    sys.exit(main())
