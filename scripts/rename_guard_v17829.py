# -*- coding: utf-8 -*-
"""v17.8.29 部门测试编号切换专项校验。

用法：
    python scripts/rename_guard_v17829.py <app 目录>

覆盖：插件注册、路由、页面、导航、跨插件链接、旧 URL 失效、权限、
独立库/附件迁移、表登记、模板端点、静态资源和经典版插件隔离。
"""
import os
import re
import sqlite3
import sys
import traceback

APP_DIR = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else '.')
sys.path.insert(0, APP_DIR)
os.chdir(APP_DIR)

import app as A  # noqa: E402
import plugin_system  # noqa: E402

A.app.config['TESTING'] = True
A.app.config['PROPAGATE_EXCEPTIONS'] = False
C = A.app.test_client()
with A.app.app_context():
    plugin_system.init_plugin_tables()

QT = os.path.join(APP_DIR, 'data', 'dept_testing.db')
B = os.path.join(APP_DIR, 'business.db')
OLD = 'quality_testing'
NEW = 'dept_testing'
CLASSIC = 'quality_testing_classic'
CLASSIC_INSTALLED = False

failures = []
checks = 0


def ok(cond, msg):
    global checks
    checks += 1
    if not cond:
        failures.append(msg)


def db(path):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    return c


def one(path, sql, params=()):
    c = db(path)
    try:
        r = c.execute(sql, params).fetchone()
        return dict(r) if r else None
    finally:
        c.close()


def all_rows(path, sql, params=()):
    c = db(path)
    try:
        return [dict(r) for r in c.execute(sql, params).fetchall()]
    finally:
        c.close()


def get(path, expected=(200,), follow=True):
    global checks
    checks += 1
    try:
        r = C.get(path, follow_redirects=follow)
        if r.status_code not in expected:
            failures.append('%s -> %s (expected %s)' % (path, r.status_code, expected))
        return r
    except Exception:
        failures.append('%s exception\n%s' % (path, traceback.format_exc()))
        return None


def login(username, password):
    C.get('/logout', follow_redirects=True)
    r = C.post('/login', data={'username': username, 'password': password}, follow_redirects=True)
    ok(r.status_code == 200, 'login %s -> %s' % (username, r.status_code))


def strip_classic(text):
    return text.replace(CLASSIC, '')


def test_registry_and_data():
    global CLASSIC_INSTALLED
    CLASSIC_INSTALLED = bool(one(B, 'SELECT 1 FROM plugin_registry WHERE id=?', (CLASSIC,)))
    reg = one(B, 'SELECT id,name,enabled,version,install_type FROM plugin_registry WHERE id=?', (NEW,))
    ok(bool(reg), 'plugin_registry missing %s' % NEW)
    if reg:
        ok(reg['enabled'] == 1, 'dept_testing not enabled')
        ok(reg['version'] == '17.8.29.3', 'registry version=%s' % reg['version'])
    ok(not one(B, 'SELECT 1 FROM plugin_registry WHERE id=?', (OLD,)), 'old registry row still exists')

    tabs = all_rows(B, 'SELECT plugin_id, actual_name FROM plugin_tables ORDER BY actual_name')
    new_tabs = [t for t in tabs if t['plugin_id'] == NEW]
    old_tabs = [t for t in tabs if t['plugin_id'] == OLD]
    ok(len(new_tabs) >= 30, 'dept_testing plugin_tables=%s < 30' % len(new_tabs))
    ok(not old_tabs, 'old plugin_tables rows still exist: %s' % old_tabs[:3])
    ok(any(t['actual_name'] == 'qt_campaigns' for t in new_tabs), 'qt_campaigns not registered under dept_testing')
    ok(any(t['actual_name'] == 'dt_batches' for t in new_tabs), 'dt_batches not registered under dept_testing')

    subs = one(B, 'SELECT COUNT(*) c FROM user_plugins WHERE plugin_id=?', (OLD,))
    ok(subs['c'] == 0, 'old user_plugins subscriptions=%s' % subs['c'])

    ok(os.path.isfile(QT), 'dept_testing.db missing')
    ok(os.path.isdir(os.path.join(APP_DIR, 'data', 'dept_testing_uploads')), 'dept_testing_uploads missing')
    integrity = one(QT, 'PRAGMA integrity_check')
    ok(integrity and list(integrity.values())[0] == 'ok', 'dept_testing.db integrity check failed')

    # 迁移证据里的源/目标计数必须一致；当前库只会在测试后增长，不能反向变小。
    report_path = os.path.join(APP_DIR, 'data', 'dept_testing_migration_v22.json')
    if CLASSIC_INSTALLED:
        ok(os.path.isfile(report_path), 'migration report missing')
    # 纯净包里经典版已被移除，迁移报告可以随插件一起清理；旧插件必须已不存在。
    if os.path.isfile(report_path):
        import json
        report = json.load(open(report_path, encoding='utf-8'))
        ok(report.get('from') == OLD and report.get('to') == NEW, 'migration report ids wrong')
        ok(report.get('source_counts') == report.get('target_counts'), 'migration counts mismatch')
        ok(report.get('source_upload_files') == report.get('target_upload_files'),
           'migration upload counts mismatch')
        for tbl, n in (report.get('target_counts') or {}).items():
            cur = one(QT, 'SELECT COUNT(*) c FROM %s' % tbl)['c']
            ok(cur >= n, '%s now %s < migrated %s' % (tbl, cur, n))


def test_routes():
    rules = list(A.app.url_map.iter_rules())
    dept_eps = sorted({r.endpoint for r in rules if r.endpoint.startswith(NEW + '.')})
    old_eps = sorted({r.endpoint for r in rules if r.endpoint.startswith(OLD + '.')})
    classic_eps = sorted({r.endpoint for r in rules if r.endpoint.startswith(CLASSIC + '.')})
    ok(len(dept_eps) >= 100, 'dept_testing endpoints=%s < 100' % len(dept_eps))
    ok(not old_eps, 'old quality_testing endpoints still registered: %s' % old_eps[:5])
    if CLASSIC_INSTALLED:
        ok(len(classic_eps) >= 4, 'classic endpoints lost: %s' % len(classic_eps))
    else:
        ok(not classic_eps, 'classic endpoints remain in pure package: %s' % classic_eps[:4])
    bad_prefix = [r.rule for r in rules if r.endpoint.startswith(NEW + '.') and not r.rule.startswith('/dept_testing')]
    ok(not bad_prefix, 'dept_testing rule outside /dept_testing: %s' % bad_prefix[:5])

    m = plugin_system.plugin_manifest(NEW)
    ok(bool(m), 'plugin manifest not registered')
    if m:
        ok(m.get('id') == NEW, 'manifest id=%s' % m.get('id'))
        ok(m.get('endpoint') == NEW + '.home', 'manifest endpoint=%s' % m.get('endpoint'))
        ok(m.get('url_prefix') == '/dept_testing', 'manifest prefix=%s' % m.get('url_prefix'))

    # 所有模板和代码里的 dept_testing.* endpoint 必须真实存在。
    known = set(A.app.view_functions)
    bad = []
    for root, _, files in os.walk(os.path.join(APP_DIR, 'plugins', 'dept_testing')):
        for f in files:
            if not f.endswith(('.py', '.html')):
                continue
            p = os.path.join(root, f)
            text = open(p, encoding='utf-8', errors='ignore').read()
            for ep in re.findall(r'url_for\([\'"](' + NEW + r'\.[^\'"]+)', text):
                if ep not in known:
                    bad.append('%s -> %s' % (os.path.relpath(p, APP_DIR), ep))
    ok(not bad, 'unknown dept_testing endpoints: %s' % bad[:8])

    # 旧 URL 必须失效：允许平台守卫 302 到插件中心，但不能落到页面或 500。
    for path in ('/quality_testing/', '/quality_testing/home', '/quality_testing/tasks',
                 '/quality_testing/settings', '/quality_testing/defects'):
        r = get(path, (302, 404, 410), follow=False)
        if r:
            ok(r.status_code != 200, '%s still returns 200' % path)
            loc = r.headers.get('Location') or ''
            ok('/dept_testing' not in loc, '%s redirects to new plugin, should be denied' % path)

    # 新入口和经典版互不影响。
    get('/quality_testing_classic', (200,))
    get('/plugin-shell/dept_testing', (200,))


def test_pages_and_nav():
    login('admin', 'admin123')
    camp = one(QT, 'SELECT id FROM qt_campaigns ORDER BY id LIMIT 1')
    rnd = one(QT, 'SELECT id, campaign_id FROM qt_rounds ORDER BY id LIMIT 1')
    batch = one(QT, 'SELECT id FROM dt_batches ORDER BY id LIMIT 1')
    ok(bool(camp and rnd and batch), 'no demo campaign/round/batch')
    if not (camp and rnd and batch):
        return
    cid, rid = camp['id'], rnd['id']
    pages = [
        '/dept_testing', '/dept_testing/', '/dept_testing/home', '/dept_testing/tasks',
        '/dept_testing/tasks/new', '/dept_testing/tasks/new?product=NB2&version=4.0.0',
        '/dept_testing/assets', '/dept_testing/assets?tab=suites',
        '/dept_testing/defects', '/dept_testing/defects?status=已关闭',
        '/dept_testing/bugs', '/dept_testing/analytics', '/dept_testing/library',
        '/dept_testing/library/trace', '/dept_testing/settings', '/dept_testing/whitepaper',
        '/dept_testing/campaigns', '/dept_testing/campaigns/%s/trace' % cid,
        '/dept_testing/tasks/%s' % cid,
        '/dept_testing/tasks/%s?tab=transfer&rid=%s' % (cid, rid),
        '/dept_testing/tasks/%s?tab=scope&rid=%s' % (cid, rid),
        '/dept_testing/tasks/%s?tab=exec&rid=%s' % (cid, rid),
        '/dept_testing/tasks/%s?tab=defects&rid=%s' % (cid, rid),
        '/dept_testing/tasks/%s?tab=report&rid=%s' % (cid, rid),
        '/dept_testing/rounds/%s' % rid, '/dept_testing/rounds/%s/report.html' % rid,
        '/dept_testing/batch/%s' % batch['id'],
        '/dept_testing/__openapi/datasets',
    ]
    for p in pages:
        get(p)
    d = one(QT, 'SELECT id,campaign_id FROM qt_defects ORDER BY id LIMIT 1')
    if d:
        get('/dept_testing/tasks/%s/defects/%s/edit' % (d['campaign_id'], d['id']))
    a = one(QT, 'SELECT id FROM qt_artifacts ORDER BY id LIMIT 1')
    if a:
        get('/dept_testing/artifacts/%s/download' % a['id'])

    home = get('/')
    if home:
        body = home.get_data(as_text=True)
        ok('/dept_testing' in body, 'home has no dept_testing entry')
        ok('/quality_testing"' not in body and "/quality_testing/" not in body,
           'home still has old quality_testing entry')

    adm = get('/admin/plugins')
    if adm:
        body = strip_classic(adm.get_data(as_text=True))
        ok('dept_testing' in body, 'plugin admin page missing dept_testing')
        ok(OLD not in body, 'plugin admin page still contains old quality_testing')
        ok('17.8.29.3' in body, 'plugin admin page does not show 17.8.29.0')

    # 跨插件详情页的链接必须指向新插件。
    dem = one(os.path.join(APP_DIR, 'data', 'demand_order.db'),
              'SELECT id FROM demand_order_orders ORDER BY id LIMIT 1')
    ver = one(os.path.join(APP_DIR, 'data', 'version_plan.db'),
              'SELECT version_no FROM version_plan_versions ORDER BY id LIMIT 1')
    wbs = one(B, 'SELECT id FROM wbs_projects ORDER BY id LIMIT 1')
    cross = []
    if dem:
        cross.append('/demand_orders/%s' % dem['id'])
    if ver:
        cross.append('/version_plan/versions/%s' % ver['version_no'])
    if wbs:
        cross.append('/wbs/%s' % wbs['id'])
    for p in cross:
        r = get(p)
        if not r:
            continue
        body = strip_classic(r.get_data(as_text=True))
        ok('/dept_testing' in body, '%s has no dept_testing link' % p)
        ok(OLD not in body, '%s still links old quality_testing' % p)

    # 管理员退出后未登录访问必须回登录页，不能泄露页面。
    C.get('/logout', follow_redirects=True)
    r = get('/dept_testing/home', (302,), follow=False)
    if r:
        ok('/login' in (r.headers.get('Location') or ''), 'unauthenticated dept_testing did not redirect to login')

    # 普通账号可看业务页；设置页可看但成员调整必须被拒绝。
    login('guest.qa', '123456')
    get('/dept_testing/home')
    get('/dept_testing/settings')
    r = C.post('/dept_testing/settings/members', data={'username': 'admin', 'role_admin': 'admin'},
               follow_redirects=True)
    ok(r.status_code == 200, 'guest member post status=%s' % r.status_code)
    ok('只有测试管理员' in r.get_data(as_text=True), 'guest member post was not denied')


def test_static_and_source():
    # 静态资源不能断。
    css = None
    for root, _, files in os.walk(os.path.join(APP_DIR, 'plugins', 'dept_testing', 'static')):
        for f in files:
            if f.endswith('.css'):
                css = os.path.relpath(os.path.join(root, f), os.path.join(APP_DIR, 'plugins', 'dept_testing', 'static'))
                break
        if css:
            break
    if css:
        get('/dept_testing/static/' + css.replace(os.sep, '/'))
    ok(os.path.isfile(os.path.join(APP_DIR, 'plugins', 'dept_testing', 'static', 'whitepaper',
                                  'quality-testing-whitepaper.html')),
       'whitepaper static file missing')

    # 代码里不能再出现旧插件 id（迁移函数和经典版除外）。
    bad = []
    for root, _, files in os.walk(APP_DIR):
        if any(x in root for x in ('__pycache__', os.sep + 'data', os.sep + '.git', 'quality_testing_classic')):
            continue
        for f in files:
            if not f.endswith(('.py', '.html', '.js', '.css')):
                continue
            p = os.path.join(root, f)
            text = open(p, encoding='utf-8', errors='ignore').read()
            if f in ('db_migrations.py', 'build_portable.py'):
                continue
            for m in re.finditer(r'quality_testing(?!_classic)', text):
                line = text.count('\n', 0, m.start()) + 1
                bad.append('%s:%s' % (os.path.relpath(p, APP_DIR), line))
    ok(not bad, 'source still references old id: %s' % bad[:8])


def main():
    for fn in (test_registry_and_data, test_routes, test_pages_and_nav, test_static_and_source):
        try:
            fn()
        except Exception:
            failures.append('%s exception\n%s' % (fn.__name__, traceback.format_exc()))
    print('RENAME_CHECKS=%s FAILURES=%s' % (checks, len(failures)))
    for f in failures:
        print('FAIL', f)
    if failures:
        sys.exit(1)
    print('RENAME_GUARD_OK')


if __name__ == '__main__':
    main()
