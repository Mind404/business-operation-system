# -*- coding: utf-8 -*-
"""v17.8.20 全链路真实使用串测：需求工单 -> 版本规划 -> WBS -> 部门测试。

用法（建议在 app 的临时副本上跑，避免污染演示库）：
    python scripts/e2e_chain_v17820.py <app 目录>

检查点：
1. 版本范围内的需求数 = 需求工单里同产品+同版本的有效需求数；
2. 新测试任务页选完产品/版本后，测试范围、测试周期、产品负责人、测试负责人、
   软件版本编号、下载地址占位等自动带出，空 GET 参数不覆盖默认值；
3. 创建任务后，需求/WBS 用例进入部门测试，转测单字段落库；
4. 三方向研发确认 -> 测试负责人接测，版本状态写回「测试中」。
"""
import json
import os
import re
import sqlite3
import sys
import traceback

APP_DIR = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else '.')
sys.path.insert(0, APP_DIR)
os.chdir(APP_DIR)

import app as A
import version_chain as VC
A.app.config['TESTING'] = True
A.app.config['PROPAGATE_EXCEPTIONS'] = False
C = A.app.test_client()

QT = os.path.join(APP_DIR, 'data', 'quality_testing.db')
DEM = os.path.join(APP_DIR, 'data', 'demand_order.db')
VP = os.path.join(APP_DIR, 'data', 'version_plan.db')
B = os.path.join(APP_DIR, 'business.db')

PRODUCT = 'NB2'
VERSION = '3.9.0'
SWCODE = 'NB2-390-E2E-020'

failures = []
checks = 0


def ok(cond, msg):
    global checks
    checks += 1
    if not cond:
        failures.append(msg)


def one(path, sql, params=()):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    try:
        r = c.execute(sql, params).fetchone()
        return dict(r) if r else None
    finally:
        c.close()


def rows(path, sql, params=()):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, params).fetchall()]
    finally:
        c.close()


def login(username):
    C.get('/logout', follow_redirects=True)
    r = C.post('/login', data={'username': username, 'password': 'admin123'}, follow_redirects=True)
    ok(r.status_code == 200, 'login %s -> %s' % (username, r.status_code))


def main():
    with A.app.app_context():
        snap = VC.version_snapshot(VERSION, PRODUCT)
    ok(snap.get('version_status') == '开发中', 'version status=%s' % snap.get('version_status'))
    ok(snap.get('transfer_ready') is True, 'chain not ready: %s' % snap.get('transfer_blocker'))
    demands = snap.get('demands') or []
    demand_rows = rows(DEM, "SELECT no FROM demand_order_orders WHERE version_no=? AND COALESCE(version_product,'')=? "
                            "AND COALESCE(status,'')<>'已关闭' AND COALESCE(review_result,'') NOT IN "
                            "('不做','不通过','驳回','已拒绝')", (VERSION, PRODUCT))
    ok(len(demands) == len(demand_rows),
       'demand count mismatch: snapshot=%s demand_db=%s' % (len(demands), len(demand_rows)))
    ok(len(demands) >= 1, 'no demands for chain')
    wbs = snap.get('wbs') or {}
    ok(wbs.get('total', 0) >= len(demands), 'WBS total=%s < demands=%s' % (wbs.get('total'), len(demands)))
    # 版本级交付任务（客户验证包、发布材料）按设计不阻塞转测，只校验需求 WBS 是否收口。
    ok(wbs.get('demand_pending') == 0 and wbs.get('demand_pending_approval') == 0,
       'demand WBS not closed: pending=%s approval=%s' % (
           wbs.get('demand_pending'), wbs.get('demand_pending_approval')))

    # 只选产品时不能把“今天”当成计划发布日期；选完版本后才由版本规划带出。
    login('zhang.pm')
    pg0 = C.get('/quality_testing/tasks/new?product=%s' % PRODUCT, follow_redirects=True)
    html0 = pg0.get_data(as_text=True)
    ok('name="plan_release_date" value=""' in html0,
       'product-only page should not default plan release to today')
    ok('请选择该产品下的版本' in html0, 'product-only version hint missing')

    # 产品/版本空 GET 参数也必须带出版本规划默认值，不能被空值覆盖。
    qs = ('/quality_testing/tasks/new?product=%s&version=%s&owner=&software_version_code=&'
          'test_start_date=&test_end_date=&product_manager=&test_manager=&download_url=&'
          'focus_points=&basic_features=&new_features=&regression_defects=&extra_items=') % (PRODUCT, VERSION)
    pg = C.get(qs, follow_redirects=True)
    ok(pg.status_code == 200, 'task new page -> %s' % pg.status_code)
    html = pg.get_data(as_text=True)
    for needle in ('value="%s"' % VERSION, 'value="张产品"', 'value="王测试"',
                   '2027-03-15', '2027-03-22', '模块：多频段,OTA', 'name="new_feature_scope"'):
        ok(needle in html, 'task new missing prefill %s (count=%s)' % (needle, html.count(needle)))
    ok('选择产品和版本后，这里显示需求' not in html, 'scope still empty state')
    for d in demands:
        ok(d['no'] in html, 'demand %s missing from task preview' % d['no'])
    ok('该版本已有测试任务' not in html, 'chain version unexpectedly has existing task')

    # 产品负责人真实建单
    login('zhang.pm')
    data = {
        'product': PRODUCT, 'version': VERSION, 'name': '%s · %s 版本转测' % (PRODUCT, VERSION),
        'owner': 'wang.qa', 'plan_release_date': '2027-03-22',
        'test_start_date': '2027-03-15', 'test_end_date': '2027-03-22',
        'description': '模块：多频段,OTA；目标客户：南方电网；升级方式：覆盖升级，支持回滚',
        'software_version_code': SWCODE, 'download_url': 'http://build.local/nb2/3.9.0',
        'product_manager': '张产品', 'test_manager': '王测试',
        'focus_points': '模块：多频段,OTA；目标客户：南方电网',
        'basic_features': '核心业务回归 + 上一版本已知问题复测',
        'external_link': 'http://build.local/nb2/3.9.0/pkg.zip',
        'new_feature_present': '1', 'new_feature_codes': [d['no'] for d in demands],
        'regression_present': '1', 'regression_defects': '', 'extra_items': '',
    }
    r = C.post('/quality_testing/tasks/new', data=data, follow_redirects=True)
    ok(r.status_code == 200, 'create task -> %s' % r.status_code)
    body = r.get_data(as_text=True)
    ok('测试任务已创建' in body or '转测单' in body, 'create task response missing success/detail')
    camp = one(QT, "SELECT * FROM qt_campaigns WHERE product_code=? AND target_version=? "
                   "AND COALESCE(archived_at,'')='' ORDER BY id DESC LIMIT 1", (PRODUCT, VERSION))
    ok(camp is not None, 'campaign not created')
    if not camp:
        return finish()
    cid = int(camp['id'])
    ok((camp.get('owner') or '') == 'wang.qa', 'campaign owner=%s' % camp.get('owner'))
    ok('软件版本编号' in body and SWCODE in body, 'transfer code not rendered')
    rid = one(QT, 'SELECT * FROM qt_rounds WHERE campaign_id=? ORDER BY id DESC LIMIT 1', (cid,))
    ok(rid is not None, 'round not created')
    rid = int(rid['id']) if rid else 0
    tr = one(QT, "SELECT * FROM qt_transfers WHERE round_id=? ORDER BY id DESC LIMIT 1", (rid,))
    ok(tr is not None, 'transfer not created')
    if tr:
        ok((tr.get('software_version_code') or '') == SWCODE, 'transfer swcode=%s' % tr.get('software_version_code'))
        ok((tr.get('product_manager') or '') == '张产品', 'transfer pm=%s' % tr.get('product_manager'))
        ok((tr.get('test_manager') or '') == '王测试', 'transfer tm=%s' % tr.get('test_manager'))
        ok((tr.get('download_url') or '').startswith('http://build.local/nb2/3.9.0'),
           'transfer download_url=%s' % tr.get('download_url'))
    reqs = rows(QT, 'SELECT code,demand_no FROM qt_requirements WHERE campaign_id=? AND deleted_at IS NULL', (cid,))
    ok(len(reqs) == len(demands), 'requirements in campaign=%s vs demands=%s' % (len(reqs), len(demands)))
    ok(all(x['demand_no'] for x in reqs), 'requirement lost demand_no')
    cases = one(QT, "SELECT COUNT(*) c FROM qt_cases WHERE campaign_id=? AND deleted_at IS NULL", (cid,))['c']
    ok(cases >= len(demands), 'cases copied=%s' % cases)
    batch = one(QT, 'SELECT * FROM dt_batches WHERE round_id=? ORDER BY id DESC LIMIT 1', (rid,))
    ok(batch is not None, 'batch not created')

    # 未指定确认人时，产品负责人不能自己代确认三个方向
    login('zhang.pm')
    blocked = C.post('/quality_testing/tasks/%s/transfer/dev-confirm-direction' % cid, data={
        'direction': 'protocol', 'dev_protocol': '试图代确认', 'dev_ok_protocol': '1'}, follow_redirects=True)
    ok('还没有指定研发确认人' in blocked.get_data(as_text=True),
       'product owner should be blocked before assignees are set')
    tr_blocked = one(QT, "SELECT confirm_status FROM qt_transfers WHERE round_id=?", (rid,))
    ok((tr_blocked or {}).get('confirm_status') == '待研发确认',
       'status changed by unauthorized confirm=%s' % (tr_blocked or {}).get('confirm_status'))

    # 产品负责人先保存转测单，给三个方向指定三个不同确认人
    assignees = {'protocol': 'li.dev', 'iot': 'wu.dev', 'platform': 'zhao.dev'}
    login('zhang.pm')
    save = {
        'round_id': str(rid), 'software_version_code': SWCODE,
        'download_url': 'http://build.local/nb2/3.9.0', 'product_manager': '张产品',
        'test_manager': '王测试', 'focus_points': '模块：多频段,OTA；目标客户：南方电网',
        'basic_features': '核心业务回归 + 上一版本已知问题复测',
        'new_features': '', 'regression_defects': '',
        'new_feature_present': '1', 'new_feature_codes': [d['no'] for d in demands],
        'regression_present': '1', 'dev_scope_present': '1',
        'dev_owner_protocol': assignees['protocol'], 'dev_owner_iot': assignees['iot'],
        'dev_owner_platform': assignees['platform'],
        'dev_protocol': '协议栈只改状态机，不改射频参数', 'dev_iot': '物联网侧只改配置下发，不改空口协议',
        'dev_platform': '平台侧只改日志字段，不改接口返回结构', 'extra_items': '',
    }
    rs = C.post('/quality_testing/tasks/%s/transfer/save' % cid, data=save, follow_redirects=True)
    ok(rs.status_code == 200, 'save transfer -> %s' % rs.status_code)
    tr1 = one(QT, "SELECT confirm_status,dev_confirm_json FROM qt_transfers WHERE round_id=?", (rid,))
    ok((tr1 or {}).get('confirm_status') == '待研发确认', 'save transfer status=%s' % (tr1 or {}).get('confirm_status'))
    dev_json = json.loads((tr1 or {}).get('dev_confirm_json') or '{}')
    ok((dev_json.get('assignees') or {}) == assignees, 'assignees=%s' % (dev_json.get('assignees') or {}))
    ok(len(set(assignees.values())) == 3, 'assignees must be three distinct people')

    # 三个方向必须由三个不同的人各自登录确认；产品负责人不能代确认
    for key, user in (('protocol', 'li.dev'), ('iot', 'wu.dev'), ('platform', 'zhao.dev')):
        login(user)
        rr = C.post('/quality_testing/tasks/%s/transfer/dev-confirm-direction' % cid, data={
            'direction': key, 'dev_%s' % key: '%s 方向修改边界：仅本版本范围，回滚方案已确认' % key,
            'dev_ok_%s' % key: '1'}, follow_redirects=True)
        ok(rr.status_code == 200, 'dev confirm %s by %s -> %s' % (key, user, rr.status_code))
    tr2 = one(QT, "SELECT confirm_status,dev_confirm_json FROM qt_transfers WHERE round_id=?", (rid,))
    ok((tr2 or {}).get('confirm_status') == '待测试接收',
       'after dev confirm status=%s' % (tr2 or {}).get('confirm_status'))
    dev_json2 = json.loads((tr2 or {}).get('dev_confirm_json') or '{}')
    ok(all((dev_json2.get(k) or {}).get('confirmed') for k in ('protocol', 'iot', 'platform')),
       'three directions not all confirmed')

    # 测试负责人接测
    login('wang.qa')
    ra = C.post('/quality_testing/tasks/%s/transfer/test-accept' % cid,
                data={'accept_check': '1'}, follow_redirects=True)
    ok(ra.status_code == 200, 'test accept -> %s' % ra.status_code)
    body2 = ra.get_data(as_text=True)
    ok('已接测' in body2 or '测试执行' in body2, 'accept response missing success/exec')
    tr3 = one(QT, "SELECT confirm_status,test_accept_by FROM qt_transfers WHERE round_id=?", (rid,))
    ok((tr3 or {}).get('confirm_status') == '已接收', 'after accept status=%s' % (tr3 or {}).get('confirm_status'))
    rd = one(QT, 'SELECT status FROM qt_rounds WHERE id=?', (rid,))
    ok((rd or {}).get('status') == '测试中', 'round status=%s' % (rd or {}).get('status'))
    vp = one(VP, 'SELECT status FROM version_plan_versions WHERE version_no=? AND product_code=?', (VERSION, PRODUCT))
    ok((vp or {}).get('status') == '测试中', 'version status after accept=%s' % (vp or {}).get('status'))
    with A.app.app_context():
        snap2 = VC.version_snapshot(VERSION, PRODUCT)
    ok(snap2.get('test_state', {}).get('total', 0) >= 1,
       'version snapshot test batch total=%s' % snap2.get('test_state', {}).get('total'))
    ok(snap2.get('test_state', {}).get('latest', {}).get('campaign_id') == cid,
       'version snapshot latest campaign mismatch')
    return finish()


def finish():
    print('\nCHAIN_CHECKS=%d FAILURES=%d' % (checks, len(failures)))
    if failures:
        for f in failures[:50]:
            print('FAIL', f)
        return 1
    print('CHAIN_E2E_OK')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
