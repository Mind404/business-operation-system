# -*- coding: utf-8 -*-
"""旧「版本测试系统」app.db → 平台「部门测试」插件 数据迁移（旧骨架，已由 convert_legacy.py 取代）。

正式迁移请使用同目录 convert_legacy.py；它覆盖经典版共享资产、报告历史、评审日志、
转测单分域文本、缺陷墓碑，并带源库只读校验、目标库快照和回退。本文件仅保留作历史参考。

用法（在 app 目录下执行，先停服或确保没人写旧库）：
    python3 plugins/quality_testing/migrate_legacy.py /path/to/backend/app.db --dry-run
    python3 plugins/quality_testing/migrate_legacy.py /path/to/backend/app.db
    python3 plugins/quality_testing/migrate_legacy.py /path/to/backend/app.db --force   # 清空本插件数据后重导

迁移范围：campaigns / rounds / requirement_items / iteration_requirements / test_points /
test_cases / iteration_cases / iteration_case_exclusions / test_executions / transfer_orders /
test_reports / defects / defect_deletions（转为“删除后不重建”标记）/ execution_attachments /
release_artifacts（发布产物，文件在 uploads/releases）/ feedbacks（使用反馈）。
不迁移：users（改用平台账号）、app_settings、report_drafts、release_notes 与 campaign_reports
（生成型文档，按新插件重新导出 Word 即可）、白皮书。

旧库 users.id → 平台 username / display_name；找不到同名平台账号时保留显示名并标注「旧账号:xxx」。
"""
import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime

APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

TABLES_CLEAR = ['qt_campaigns', 'qt_rounds', 'qt_requirements', 'qt_points', 'qt_cases',
                'qt_case_reviewers', 'qt_case_review_logs', 'qt_iter_reqs', 'qt_iter_cases',
                'qt_iter_exclusions', 'qt_executions', 'qt_exec_attachments', 'qt_transfers',
                'qt_reports', 'qt_defects', 'qt_defect_mutes', 'qt_artifacts', 'qt_feedbacks',
                'qt_migrations']


def _ts(v):
    if v is None:
        return ''
    s = str(v)
    return s[:19] if len(s) >= 19 else s


def _tsn(v):
    s = _ts(v)
    return s or None


def _bool(v):
    return 1 if v in (1, True, '1', 'true', 'True') else 0


def open_legacy(path):
    if not os.path.isfile(path):
        raise SystemExit('旧库不存在：%s' % path)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def legacy_tables(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def load_users(con):
    if 'users' not in legacy_tables(con):
        return {}
    return {r['id']: {'username': r['username'], 'display_name': r['display_name'], 'role': r['role']}
            for r in con.execute('SELECT * FROM users')}


def resolve_user(uid, users, platform_users):
    u = users.get(uid) or {}
    username = (u.get('username') or '').strip()
    display = (u.get('display_name') or '').strip()
    if username and username in platform_users:
        return platform_users[username], (platform_users[username] or display)
    if username:
        return username, display or username
    return '', display or ('旧账号:%s' % uid if uid else '')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('legacy_db')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--force', action='store_true', help='清空本插件已有数据后重新导入')
    ap.add_argument('--attachments', default='', help='旧附件根目录（默认取旧库同级的 uploads）')
    args = ap.parse_args()

    legacy = open_legacy(args.legacy_db)
    tables = legacy_tables(legacy)
    required = ['campaigns', 'rounds', 'requirement_items', 'test_cases', 'test_executions']
    missing = [x for x in required if x not in tables]
    if missing:
        raise SystemExit('旧库里缺少核心表：%s；请确认这是版本测试系统的 app.db' % ', '.join(missing))

    counts = {t: legacy.execute('SELECT COUNT(*) FROM %s' % t).fetchone()[0]
              for t in ['campaigns', 'rounds', 'requirement_items', 'test_points', 'test_cases',
                        'test_executions', 'transfer_orders', 'test_reports', 'defects',
                        'execution_attachments', 'release_artifacts', 'feedbacks'] if t in tables}
    print('[旧库] %s' % args.legacy_db)
    for k, v in counts.items():
        print('  %-24s %d' % (k, v))
    if args.dry_run:
        print('[dry-run] 只统计，不写库。')
        return

    from app import app
    from plugins.quality_testing import qt_db as D

    with app.app_context():
        D.ensure()
        con = D.db()
        cur = con.execute('SELECT COUNT(*) FROM %s' % D.t('qt_campaigns')).fetchone()[0]
        if cur and not args.force:
            raise SystemExit('本插件已有 %d 个测试任务。确认要重导请加 --force（会清空本插件数据，平台批次 source=qt 一并清理）' % cur)
        if args.force:
            for name in TABLES_CLEAR:
                try:
                    con.execute('DELETE FROM %s' % D.t(name))
                except Exception:
                    pass
            con.execute('DELETE FROM %s WHERE COALESCE(source,"")="qt"' % D.t('dt_batches'))
            con.execute('DELETE FROM %s WHERE batch_id NOT IN (SELECT id FROM %s)' % (D.t('dt_items'), D.t('dt_batches')))
            con.commit()
            print('[清理] 已清空本插件旧数据')

        platform_users = {}
        try:
            mcon = sqlite3.connect(app.config['DATABASE'])
            mcon.row_factory = sqlite3.Row
            platform_users = {r['username']: r['display_name'] for r in mcon.execute(
                'SELECT username, display_name FROM users WHERE COALESCE(deleted,0)=0').fetchall()}
            mcon.close()
        except Exception as e:
            print('[警告] 读平台用户失败：%s' % e)
        users = load_users(legacy)
        # 旧系统的执行附件固定落在 backend/uploads/executions/<stored_name>，
        # 数据库里只有 stored_name，没有绝对路径；这里按旧库同级的 uploads 目录查找。
        legacy_dir = os.path.dirname(os.path.abspath(args.legacy_db))
        attach_root = args.attachments or os.path.join(legacy_dir, 'uploads')
        attach_dirs = [os.path.join(attach_root, 'executions'), attach_root,
                       os.path.join(legacy_dir, 'uploads', 'executions')]

        stat = {}

        def bump(k, n=1):
            stat[k] = stat.get(k, 0) + n

        # ---------- 任务 ----------
        cmap = {}
        for c in legacy.execute('SELECT * FROM campaigns ORDER BY id'):
            owner_u, owner_n = resolve_user(c['owner_id'], users, platform_users)
            creator_u, creator_n = resolve_user(c['created_by'], users, platform_users)
            m = re.search(r'\d+\.\d+(?:\.\d+)?', c['name'] or '')
            tv = m.group(0) if m else ''
            new_id = D.run('INSERT INTO %s(name, product_code, target_version, owner, description, plan_release_date, '
                           'status, created_by, created_at, archived_at, updated_at) VALUES (?,?,?, ?,?,?,?,?,?,?,?)'
                           % D.t('qt_campaigns'),
                           (c['name'], '', tv, owner_n or creator_n, c['description'] or '', c['plan_release_date'] or '',
                            'archived' if (c['status'] or '') == 'archived' else 'active',
                            creator_u or creator_n, _ts(c['created_at']), _tsn(c['archived_at']), _ts(c['created_at'])))
            cmap[c['id']] = new_id
            bump('campaigns')

        # 产品代码：旧库没有该字段，按任务名里的型号粗略识别，其余留空由人工补
        for c in legacy.execute('SELECT * FROM campaigns'):
            name = c['name'] or ''
            code = ''
            for token in ('NB2', 'NB-IoT二代', 'NB', 'GW2', 'GW', 'RF', 'CL'):
                if token.lower() in name.lower():
                    code = token
                    break
            if code:
                D.run('UPDATE %s SET product_code=? WHERE id=?' % D.t('qt_campaigns'), (code, cmap[c['id']]))

        # ---------- 迭代 ----------
        rmap = {}
        for r in legacy.execute('SELECT * FROM rounds ORDER BY id'):
            if r['campaign_id'] not in cmap:
                continue
            creator_u, creator_n = resolve_user(r['created_by'], users, platform_users)
            new_id = D.run('INSERT INTO %s(campaign_id, name, description, iteration_no, version_no, is_release, '
                           'start_date, end_date, status, conclusion, created_by, created_at, updated_at) '
                           'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_rounds'),
                           (cmap[r['campaign_id']], r['name'], r['description'] or '', r['iteration_no'] or 0,
                            r['version_no'] or '', _bool(r['is_release']), r['start_date'] or '',
                            r['end_date'] or '', '准备中', '', creator_u or creator_n,
                            _ts(r['created_at']), _ts(r['created_at'])))
            rmap[r['id']] = new_id
            bump('rounds')

        # 任务名里没有版本号时，用第一轮迭代的版本号回填目标版本
        for old_cid, new_cid in cmap.items():
            if not D.scalar('SELECT target_version FROM %s WHERE id=?' % D.t('qt_campaigns'), (new_cid,)):
                v = D.scalar('SELECT version_no FROM %s WHERE campaign_id=? AND COALESCE(version_no,"")!="" '
                             'ORDER BY iteration_no, id LIMIT 1' % D.t('qt_rounds'), (new_cid,), '')
                if v:
                    D.run('UPDATE %s SET target_version=? WHERE id=?' % D.t('qt_campaigns'), (v, new_cid))

        # ---------- 需求 ----------
        qmap = {}
        if 'requirement_items' in tables:
            for x in legacy.execute('SELECT * FROM requirement_items ORDER BY id'):
                if x['campaign_id'] not in cmap:
                    continue
                new_id = D.run('INSERT INTO %s(campaign_id, code, title, description, priority, req_type, source, '
                               'system_type, module, developer, tester, acceptance, deleted_at, deleted_by, '
                               'created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_requirements'),
                               (cmap[x['campaign_id']], x['code'] or '', x['title'], x['description'] or '',
                                x['priority'] or '中', x['req_type'] or '', x['source'] or '',
                                x['system_type'] or '', x['module'] or '', x['developer'] or '',
                                x['tester'] or '', x['acceptance'] or '', _tsn(x['deleted_at']),
                                x['deleted_by'] or 0, _ts(x['created_at']), _ts(x['updated_at'])))
                qmap[x['id']] = new_id
                bump('requirements')

        # ---------- 测试点 ----------
        pmap = {}
        if 'test_points' in tables:
            for x in legacy.execute('SELECT * FROM test_points ORDER BY id'):
                if x['campaign_id'] not in cmap:
                    continue
                new_id = D.run('INSERT INTO %s(campaign_id, code, requirement_id, title, design_method, expected, '
                               'deleted_at, deleted_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)'
                               % D.t('qt_points'),
                               (cmap[x['campaign_id']], x['code'] or '', qmap.get(x['requirement_id'], 0),
                                x['title'], x['design_method'] or '', x['expected'] or '', _tsn(x['deleted_at']),
                                x['deleted_by'] or 0, _ts(x['created_at']), _ts(x['updated_at'])))
                pmap[x['id']] = new_id
                bump('points')

        # ---------- 用例 ----------
        casemap = {}
        for x in legacy.execute('SELECT * FROM test_cases ORDER BY id'):
            if x['campaign_id'] not in cmap:
                continue
            new_id = D.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, '
                           'case_type, test_env, precondition, steps, expected, review_status, '
                           'final_reviewed_at, deleted_at, deleted_by, created_at, updated_at) '
                           'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_cases'),
                           (cmap[x['campaign_id']], x['code'] or '', x['ref_code'] or '', x['title'],
                            qmap.get(x['requirement_id'], 0), pmap.get(x['test_point_id'], 0),
                            x['priority'] or '中', x['case_type'] or '', x['test_env'] or '',
                            x['precondition'] or '', x['steps'] or '', x['expected'] or '',
                            x['review_status'] or 'draft', _tsn(x['final_reviewed_at']), _tsn(x['deleted_at']),
                            x['deleted_by'] or 0, _ts(x['created_at']), _ts(x['updated_at'])))
            casemap[x['id']] = new_id
            bump('cases')

        # ---------- 迭代范围 ----------
        if 'iteration_requirements' in tables:
            for x in legacy.execute('SELECT * FROM iteration_requirements ORDER BY id'):
                if x['round_id'] in rmap and x['requirement_id'] in qmap:
                    D.run('INSERT INTO %s(round_id, requirement_id, covered, updated_at) VALUES (?,?,?,?)'
                          % D.t('qt_iter_reqs'), (rmap[x['round_id']], qmap[x['requirement_id']],
                                                 _bool(x['covered']), _ts(x['updated_at'])))
                    bump('iter_reqs')
        if 'iteration_cases' in tables:
            for x in legacy.execute('SELECT * FROM iteration_cases ORDER BY id'):
                if x['round_id'] in rmap and x['case_id'] in casemap:
                    D.run('INSERT INTO %s(round_id, case_id, created_at) VALUES (?,?,?)' % D.t('qt_iter_cases'),
                          (rmap[x['round_id']], casemap[x['case_id']], _ts(x['created_at'])))
                    bump('iter_cases')
        if 'iteration_case_exclusions' in tables:
            for x in legacy.execute('SELECT * FROM iteration_case_exclusions ORDER BY id'):
                if x['round_id'] in rmap and x['case_id'] in casemap:
                    D.run('INSERT INTO %s(round_id, case_id, created_at) VALUES (?,?,?)' % D.t('qt_iter_exclusions'),
                          (rmap[x['round_id']], casemap[x['case_id']], _ts(x['created_at'])))
                    bump('exclusions')

        # ---------- 转测单 ----------
        if 'transfer_orders' in tables:
            for x in legacy.execute('SELECT * FROM transfer_orders ORDER BY id'):
                if x['round_id'] not in rmap:
                    continue
                upd_u, upd_n = resolve_user(x['updated_by'], users, platform_users)
                def _map_ids(raw):
                    try:
                        ids = json.loads(raw or '[]')
                    except Exception:
                        ids = []
                    return json.dumps([qmap[i] for i in ids if i in qmap], ensure_ascii=False)
                D.run('INSERT INTO %s(round_id, software_version, hw_sn, download_url, product_manager, test_manager, '
                      'new_features, new_feature_req_ids, regression_defects, regression_defect_nos, basic_features, '
                      'basic_feature_req_ids, focus_points, updated_by, updated_at) '
                      'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_transfers'),
                      (rmap[x['round_id']], x['software_version'] or '', x['hw_sn'] or '', x['download_url'] or '',
                       x['product_manager'] or '', x['test_manager'] or '', x['new_features'] or '',
                       _map_ids(x['new_feature_req_ids']), x['regression_defects'] or '',
                       x['regression_defect_nos'] or '', x['basic_features'] or '',
                       _map_ids(x['basic_feature_req_ids']), x['focus_points'] or '', upd_n,
                       _ts(x['updated_at'])))
                bump('transfers')

        # ---------- 执行结果 ----------
        emap = {}
        for x in legacy.execute('SELECT * FROM test_executions ORDER BY id'):
            if x['round_id'] not in rmap or x['case_id'] not in casemap:
                continue
            new_id = D.run('INSERT INTO %s(round_id, case_id, result, actual, executor, exec_date, bug_no, '
                           'defect_status, remark, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)' % D.t('qt_executions'),
                           (rmap[x['round_id']], casemap[x['case_id']], x['result'] or 'notrun',
                            x['actual'] or '', x['executor'] or '', x['exec_date'] or '', x['bug_no'] or '',
                            x['defect_status'] or '待修复', x['remark'] or '', _ts(x['updated_at'])))
            emap[x['id']] = new_id
            bump('executions')

        # ---------- 附件 ----------
        if 'execution_attachments' in tables:
            for x in legacy.execute('SELECT * FROM execution_attachments ORDER BY id'):
                exec_id = emap.get(x['exec_id'])
                if not exec_id:
                    continue
                row = D.one('SELECT round_id FROM %s WHERE id=?' % D.t('qt_executions'), (exec_id,))
                if not row:
                    continue
                folder = os.path.join(D._upload_root() if hasattr(D, '_upload_root') else
                                      os.path.join(APP_DIR, 'data', 'quality_testing_uploads'),
                                      str(row['round_id']), str(exec_id))
                os.makedirs(folder, exist_ok=True)
                src = (x['attachment_path'] if 'attachment_path' in x.keys() else '').strip()
                stored = (x['stored_name'] or os.path.basename(src) or '').strip()
                found = ''
                if src and os.path.isfile(src):
                    found = src
                elif stored:
                    for d in attach_dirs:
                        cand = os.path.join(d, stored)
                        if os.path.isfile(cand):
                            found = cand
                            break
                if not found or not stored:
                    bump('attachments_missing')
                    continue
                dst = os.path.join(folder, stored)
                shutil.copy2(found, dst)
                D.run('INSERT INTO %s(exec_id, file_name, original_name, stored_name, size, created_at) '
                      'VALUES (?,?,?,?,?,?)' % D.t('qt_exec_attachments'),
                      (exec_id, x['file_name'] or '', x['original_name'] or x['file_name'] or '', stored,
                       x['size'] or os.path.getsize(dst), _ts(x['created_at'])))
                bump('attachments')

        # ---------- 报告 ----------
        if 'test_reports' in tables:
            for x in legacy.execute('SELECT * FROM test_reports ORDER BY id'):
                if x['round_id'] not in rmap:
                    continue
                up_u, up_n = resolve_user(x['uploaded_by'], users, platform_users)
                D.run('INSERT INTO %s(round_id, title, url, uploaded_by, uploaded_at) VALUES (?,?,?,?,?)'
                      % D.t('qt_reports'),
                      (rmap[x['round_id']], x['title'] or '测试报告', x['url'] or '', up_n, _ts(x['uploaded_at'])))
                bump('reports')

        # ---------- 发布产物（release_artifacts + uploads/releases） ----------
        if 'release_artifacts' in tables:
            art_dirs = [os.path.join(attach_root, 'releases'), os.path.join(legacy_dir, 'uploads', 'releases')]
            art_categories = {'发布版本包', '测试报告', '测试原始数据', '发布说明', '日志与截图', '其他'}
            for x in legacy.execute('SELECT * FROM release_artifacts ORDER BY id'):
                new_cid = cmap.get(x['campaign_id'])
                if not new_cid:
                    bump('artifacts_orphan')
                    continue
                new_rid = rmap.get(x['round_id']) or 0
                _, up_n = resolve_user(x['uploaded_by'], users, platform_users)
                stored = (x['stored_name'] or '').strip()
                found = ''
                if stored:
                    for d in art_dirs:
                        cand = os.path.join(d, stored)
                        if os.path.isfile(cand):
                            found = cand
                            break
                folder = (os.path.join(APP_DIR, 'data', 'quality_testing_uploads', 'artifacts', str(new_cid),
                                       str(new_rid)) if new_rid
                          else os.path.join(APP_DIR, 'data', 'quality_testing_uploads', 'artifacts', str(new_cid)))
                if not stored or not found:
                    bump('artifacts_missing')
                    continue
                os.makedirs(folder, exist_ok=True)
                shutil.copy2(found, os.path.join(folder, stored))
                category = (x['category'] or '其他').strip()
                if category not in art_categories:
                    category = '其他'
                D.run('INSERT INTO %s(campaign_id, round_id, category, title, file_name, stored_name, size, note, '
                      'uploaded_by, uploaded_at) VALUES (?,?,?,?,?,?,?,?,?,?)' % D.t('qt_artifacts'),
                      (new_cid, new_rid, category, x['file_name'] or stored, x['file_name'] or stored, stored,
                       x['size'] or os.path.getsize(os.path.join(folder, stored)), '', up_n,
                       _ts(x['uploaded_at'])))
                bump('artifacts')

        # ---------- 使用反馈 ----------
        if 'feedbacks' in tables:
            for x in legacy.execute('SELECT * FROM feedbacks ORDER BY id'):
                cr_u, cr_n = resolve_user(x['created_by'], users, platform_users)
                rp_u, rp_n = resolve_user(x['replied_by'], users, platform_users)
                status = (x['status'] or '待处理').strip()
                if status not in ('待处理', '已处理'):
                    status = '已处理'
                D.run('INSERT INTO %s(campaign_id, round_id, category, content, page_path, contact, status, reply, '
                      'created_by, replied_by, replied_at, created_at, updated_at) '
                      'VALUES (0,0,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_feedbacks'),
                      ((x['category'] or '使用问题').strip(), x['content'] or '', x['page_path'] or '',
                       x['contact'] or '', status, x['reply'] or '', cr_n, rp_n,
                       _tsn(x['replied_at']), _ts(x['created_at']), _ts(x['replied_at']) or _ts(x['created_at'])))
                bump('feedbacks')

        # ---------- 缺陷 ----------
        if 'defects' in tables:
            for x in legacy.execute('SELECT * FROM defects ORDER BY id'):
                cr_u, cr_n = resolve_user(x['created_by'], users, platform_users)
                D.run('INSERT INTO %s(campaign_id, round_id, requirement_id, case_id, point_id, description, '
                      'zentao_url, status, exec_id, created_by, created_at, updated_at) '
                      'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_defects'),
                      (cmap.get(x['campaign_id'], 0), rmap.get(x['round_id'], 0),
                       qmap.get(x['requirement_id'], 0), casemap.get(x['case_id'], 0),
                       pmap.get(x['test_point_id'], 0), x['description'] or '', x['zentao_url'] or '',
                       x['status'] or '待修复', emap.get(x['exec_id'], 0), cr_n or '迁移',
                       _ts(x['created_at']), _ts(x['updated_at'])))
                bump('defects')

        # ---------- 已删缺陷标记（防止编辑执行后自动重建） ----------
        if 'defect_deletions' in tables:
            for x in legacy.execute('SELECT * FROM defect_deletions ORDER BY id'):
                exec_id = emap.get(x['exec_id'])
                if not exec_id:
                    continue
                u_name = resolve_user(x['deleted_by'], users, platform_users)[1] or '迁移'
                D.run('INSERT OR REPLACE INTO %s(exec_id, created_by, created_at) VALUES (?,?,?)'
                      % D.t('qt_defect_mutes'), (exec_id, u_name, _ts(x['deleted_at'])))
                bump('defect_mutes')

        # ---------- 迭代状态 / 批次投影 ----------
        for old_rid, new_rid in rmap.items():
            agg = {r['result']: r['c'] for r in D.q(
                'SELECT result, COUNT(*) c FROM %s WHERE round_id=? GROUP BY result' % D.t('qt_executions'),
                (new_rid,))}
            executed = sum(agg.get(k, 0) for k in ('pass', 'fail', 'blocked'))
            rep = D.scalar('SELECT COUNT(*) FROM %s WHERE round_id=?' % D.t('qt_reports'), (new_rid,))
            has_order = D.scalar('SELECT COUNT(*) FROM %s WHERE round_id=?' % D.t('qt_transfers'), (new_rid,))
            total = D.scalar('SELECT COUNT(*) FROM %s WHERE round_id=? AND result!="notrun"' % D.t('qt_executions'), (new_rid,))
            status = '已完成' if (executed and rep) else ('测试中' if (executed or has_order) else '准备中')
            if agg.get('fail'):
                conclusion = '不通过'
            elif agg.get('blocked'):
                conclusion = '部分阻塞'
            elif executed:
                conclusion = '通过'
            else:
                conclusion = ''
            D.run('UPDATE %s SET status=?, conclusion=?, report_url=?, completed_at=? WHERE id=?'
                  % D.t('qt_rounds'),
                  (status, conclusion,
                   (D.one('SELECT url FROM %s WHERE round_id=? ORDER BY id DESC' % D.t('qt_reports'), (new_rid,)) or {}).get('url', ''),
                   D.now() if status == '已完成' else None, new_rid))
            D.sync_round(new_rid)
            if status == '已完成':
                snap = [x['case_id'] for x in D.q('SELECT case_id FROM %s WHERE round_id=? ORDER BY case_id'
                                                  % D.t('qt_executions'), (new_rid,))]
                if snap:
                    D.run('UPDATE %s SET case_snapshot=? WHERE id=?' % D.t('qt_rounds'),
                          (json.dumps(snap), new_rid))

        # 关联平台需求工单；工单能补出产品编码时再刷一遍批次，保证版本规划门禁能按产品匹配
        for new_cid in cmap.values():
            try:
                D.link_demand(new_cid)
            except Exception as e:
                print('[警告] 任务 %s 关联需求工单失败：%s' % (new_cid, e))
        for new_rid2 in rmap.values():
            D.sync_round(new_rid2)
            rr = D.one('SELECT status, completed_by FROM %s WHERE id=?' % D.t('qt_rounds'), (new_rid2,)) or {}
            if rr.get('status') == '已完成' and not rr.get('completed_by'):
                D.run('UPDATE %s SET completed_by=?, completed_at=? WHERE round_id=? AND status="测试完成"'
                      % D.t('dt_batches'), ('迁移导入', D.now(), new_rid2))

        summary = json.dumps(stat, ensure_ascii=False)
        D.run('INSERT INTO %s(source, stats, created_at) VALUES (?,?,?)' % D.t('qt_migrations'),
              (os.path.abspath(args.legacy_db), summary, D.now()))
        print('[完成] %s' % summary)
        if stat.get('attachments_missing'):
            print('[警告] 有 %d 个执行附件在旧库目录下找不到文件，已跳过。'
                  '若附件不在 %s，请用 --attachments 指定 uploads 的上一级目录后重跑 --force。'
                  % (stat['attachments_missing'], attach_root))
        if not stat.get('attachments'):
            print('[提示] 未导入任何执行附件；旧库 execution_attachments 为空或目录缺失。')
        if stat.get('artifacts_missing'):
            print('[警告] 有 %d 个发布产物在旧库 uploads/releases 下找不到文件，已跳过；'
                  '请确认 --attachments 指向旧后端目录（其下应有 uploads/）。' % stat['artifacts_missing'])
        print('[提示] 产品代码按任务名粗略识别，请到任务页核对；旧系统的角色/账号已映射到平台账号。')


if __name__ == '__main__':
    main()
