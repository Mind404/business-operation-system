#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
经典版 quality_testing_classic -> 原生 quality_testing 一次性数据转换器。

原则：
1. 不改源库（只读打开，前后校验 SHA256）。
2. 目标库先做数据库快照 + 上传目录压缩快照，可回退。
3. 所有对象写入 qt_legacy_map，重复执行幂等，不重复插入。
4. 迁移后自动对账：源/目标行数、附件 SHA256、关键业务口径。
5. 默认合并写入；同名任务/迭代/需求/用例优先复用目标已有行。

用法（在 repo 根目录）：
  python app/plugins/quality_testing/convert_legacy.py \
      --source app/data/quality_testing_classic.db \
      --target app/data/quality_testing.db \
      --source-uploads app/data/quality_testing_classic_uploads \
      --target-uploads app/data/quality_testing_uploads

先看结果不写库：
  ... --dry-run

回退到迁移前快照：
  ... --rollback app/data/quality_testing_backups/quality_testing_before_convert_xxx.db
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import zipfile
from datetime import datetime

TABLES = {
    'users': 'users',
    'campaigns': 'campaigns',
    'rounds': 'rounds',
    'requirements': 'requirement_items',
    'points': 'test_points',
    'cases': 'test_cases',
    'iter_reqs': 'iteration_requirements',
    'iter_cases': 'iteration_cases',
    'exclusions': 'iteration_case_exclusions',
    'executions': 'test_executions',
    'defects': 'defects',
    'defect_deletions': 'defect_deletions',
    'transfers': 'transfer_orders',
    'reports': 'test_reports',
    'report_drafts': 'report_drafts',
    'reviewers': 'case_reviewers',
    'review_logs': 'case_review_logs',
    'exec_attachments': 'execution_attachments',
    'artifacts': 'release_artifacts',
    'campaign_reports': 'campaign_reports',
    'release_notes': 'release_notes',
    'release_note_drafts': 'release_note_drafts',
    'feedbacks': 'feedbacks',
}


def now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def table_exists(con, name):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def cols(con, table):
    return [r[1] for r in con.execute('PRAGMA table_info(%s)' % table).fetchall()]


def rows(con, table, order='id'):
    if not table_exists(con, table):
        return []
    order_sql = (' ORDER BY %s' % order) if order else ''
    cur = con.execute('SELECT * FROM %s%s' % (table, order_sql))
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def one(con, sql, args=()):
    cur = con.execute(sql, args)
    row = cur.fetchone()
    if not row:
        return None
    return dict(zip([d[0] for d in cur.description], row))


def val(row, key, default=''):
    v = row.get(key)
    return default if v is None else v


def dt(v):
    if not v:
        return ''
    return str(v).replace('T', ' ')[:19]


class Converter:
    def __init__(self, args):
        self.args = args
        self.src_path = os.path.abspath(args.source)
        self.dst_path = os.path.abspath(args.target)
        if args.source_uploads:
            self.src_uploads = os.path.abspath(args.source_uploads)
        else:
            base = os.path.dirname(self.src_path)
            candidates = [
                os.path.join(os.path.dirname(base), 'uploads', 'quality_testing_classic'),
                os.path.join(base, 'quality_testing_classic_uploads'),
                os.path.join(base, 'uploads'),
            ]
            self.src_uploads = os.path.abspath(next((p for p in candidates if os.path.isdir(p)), candidates[-1]))
        self.dst_uploads = os.path.abspath(args.target_uploads or
                                           os.path.join(os.path.dirname(self.dst_path), 'quality_testing_uploads'))
        self.dry = bool(args.dry_run)
        self.source_key = 'classic:' + os.path.basename(self.src_path)
        self.stats = {}
        self.problems = []
        self.attachment_manifest = []
        self.user_map = {}
        self.camp_map = {}
        self.round_map = {}
        self.req_map = {}
        self.point_map = {}
        self.case_map = {}
        self.exec_map = {}
        self.defect_map = {}
        self._dry_map = {}
        self.src = None
        self.dst = None
        self.backup_db = ''
        self.backup_uploads = ''

    # ---------------- 基础设施 ----------------
    def open(self):
        if not os.path.exists(self.src_path):
            raise SystemExit('源库不存在：%s' % self.src_path)
        if not os.path.exists(self.dst_path):
            raise SystemExit('目标库不存在：%s（请先启动一次平台，让插件建表）' % self.dst_path)
        self.src = sqlite3.connect('file:%s?mode=ro' % self.src_path, uri=True)
        self.src.row_factory = sqlite3.Row
        self.dst = sqlite3.connect(self.dst_path, timeout=30)
        self.dst.row_factory = sqlite3.Row
        if not table_exists(self.dst, 'qt_campaigns'):
            raise SystemExit('目标库不是原生部门测试库：缺少 qt_campaigns。请先启动平台初始化插件。')
        self.dst.execute('''CREATE TABLE IF NOT EXISTS qt_legacy_map (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_db TEXT DEFAULT '',
            source_table TEXT DEFAULT '',
            legacy_id TEXT DEFAULT '',
            target_table TEXT DEFAULT '',
            target_id INTEGER DEFAULT 0,
            created_at TEXT,
            UNIQUE(source_db, source_table, legacy_id))''')
        if not self.dry:
            self.ensure_schema()
            self.dst.commit()

    def ensure_schema(self):
        """新表可能尚未随平台启动创建；转换器自己幂等补建，避免必须先重启平台。"""
        self.dst.execute('''CREATE TABLE IF NOT EXISTS qt_campaign_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id INTEGER NOT NULL, title TEXT DEFAULT '',
            file_name TEXT DEFAULT '', stored_name TEXT DEFAULT '', artifact_id INTEGER DEFAULT 0,
            size INTEGER DEFAULT 0, generated_by TEXT DEFAULT '', generated_at TEXT)''')
        self.dst.execute('''CREATE TABLE IF NOT EXISTS qt_release_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id INTEGER NOT NULL, title TEXT DEFAULT '',
            file_name TEXT DEFAULT '', stored_name TEXT DEFAULT '', artifact_id INTEGER DEFAULT 0,
            size INTEGER DEFAULT 0, generated_by TEXT DEFAULT '', generated_at TEXT)''')
        self.dst.execute('''CREATE TABLE IF NOT EXISTS qt_defect_mute_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id INTEGER NOT NULL, description TEXT NOT NULL,
            round_id INTEGER DEFAULT 0, created_by TEXT DEFAULT '', created_at TEXT,
            UNIQUE(campaign_id, description))''')
        have = set(cols(self.dst, 'qt_transfers'))
        if 'sections_json' not in have:
            self.dst.execute('ALTER TABLE qt_transfers ADD COLUMN sections_json TEXT DEFAULT ""')
        have = set(cols(self.dst, 'qt_rounds'))
        if 'case_snapshot' not in have:
            self.dst.execute('ALTER TABLE qt_rounds ADD COLUMN case_snapshot TEXT DEFAULT ""')

    def backup(self):
        if self.dry:
            return
        bdir = self.args.backup_dir or os.path.join(os.path.dirname(self.dst_path), 'quality_testing_backups')
        os.makedirs(bdir, exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        self.backup_db = os.path.join(bdir, 'quality_testing_before_convert_%s.db' % stamp)
        shutil.copy2(self.dst_path, self.backup_db)
        if os.path.isdir(self.dst_uploads):
            self.backup_uploads = os.path.join(bdir, 'quality_testing_uploads_before_convert_%s.zip' % stamp)
            with zipfile.ZipFile(self.backup_uploads, 'w', zipfile.ZIP_DEFLATED) as z:
                for root, dirs, files in os.walk(self.dst_uploads):
                    for fn in files:
                        p = os.path.join(root, fn)
                        z.write(p, os.path.relpath(p, self.dst_uploads))
        print('[backup] DB 快照：%s' % self.backup_db)
        if self.backup_uploads:
            print('[backup] 附件快照：%s' % self.backup_uploads)

    def map_get(self, source_table, legacy_id):
        key = str(legacy_id)
        if not self.dry:
            r = one(self.dst, 'SELECT target_table, target_id FROM qt_legacy_map WHERE source_db=? AND source_table=? AND legacy_id=?',
                    (self.source_key, source_table, key))
            return (r['target_table'], int(r['target_id'])) if r else None
        cache = getattr(self, '_dry_map', {})
        return cache.get((source_table, key))

    def map_put(self, source_table, legacy_id, target_table, target_id):
        key = str(legacy_id)
        if self.dry:
            if not hasattr(self, '_dry_map'):
                self._dry_map = {}
            self._dry_map[(source_table, key)] = (target_table, int(target_id))
            return
        self.dst.execute('INSERT INTO qt_legacy_map(source_db, source_table, legacy_id, target_table, target_id, created_at) '
                         'VALUES (?,?,?,?,?,?) ON CONFLICT(source_db, source_table, legacy_id) '
                         'DO UPDATE SET target_table=excluded.target_table, target_id=excluded.target_id',
                         (self.source_key, source_table, key, target_table, int(target_id), now()))

    def target_id(self, source_table, legacy_id):
        hit = self.map_get(source_table, legacy_id)
        return hit[1] if hit else 0

    def username(self, uid):
        return self.user_map.get(int(uid or 0)) or '导入'

    def insert(self, table, data):
        keys = list(data.keys())
        sql = 'INSERT INTO %s(%s) VALUES (%s)' % (table, ','.join(keys), ','.join('?' * len(keys)))
        cur = self.dst.execute(sql, tuple(data[k] for k in keys))
        return cur.lastrowid

    def update(self, table, tid, data):
        keys = list(data.keys())
        sql = 'UPDATE %s SET %s WHERE id=?' % (table, ','.join('%s=?' % k for k in keys))
        self.dst.execute(sql, tuple(data[k] for k in keys) + (tid,))

    def copy_file(self, src, subdir, preferred_name=''):
        if not src or not os.path.isfile(src):
            return '', 0, ''
        name = preferred_name or os.path.basename(src)
        base, ext = os.path.splitext(name)
        dest_dir = os.path.join(self.dst_uploads, subdir)
        os.makedirs(dest_dir, exist_ok=True)
        stored = '%s_%s%s' % (datetime.now().strftime('%Y%m%d%H%M%S%f'), hashlib.md5(src.encode('utf-8')).hexdigest()[:8], ext)
        dest = os.path.join(dest_dir, stored)
        if not self.dry:
            shutil.copy2(src, dest)
        size = os.path.getsize(src)
        digest = sha256_file(src)
        if not self.dry:
            self.attachment_manifest.append({'source': src, 'target': os.path.join(subdir, stored),
                                             'sha256': digest, 'size': size})
        return stored, size, digest

    # ---------------- 阶段 1：基础映射 ----------------
    def migrate_users(self):
        for u in rows(self.src, TABLES['users']):
            self.user_map[int(u['id'])] = u.get('username') or ('user%s' % u['id'])
        self.stats['users'] = len(self.user_map)

    def match_or_create_campaign(self, c):
        name = (c.get('name') or '').strip() or ('经典任务 %s' % c['id'])
        version = (c.get('target_version') or '').strip()
        existing = one(self.dst, 'SELECT * FROM qt_campaigns WHERE name=? AND COALESCE(target_version,"")=? ORDER BY id LIMIT 1',
                       (name, version))
        if existing:
            self.camp_map[int(c['id'])] = existing['id']
            self.map_put('campaigns', c['id'], 'qt_campaigns', existing['id'])
            return existing['id']
        owner = self.username(c.get('owner_id'))
        created_by = self.username(c.get('created_by'))
        status = 'archived' if (c.get('status') or 'active') == 'archived' else 'active'
        data = {
            'name': name, 'product_code': self.args.default_product_code or 'LEGACY',
            'target_version': version, 'owner': owner, 'description': c.get('description') or '',
            'plan_release_date': c.get('plan_release_date') or '', 'status': status,
            'created_by': created_by or '导入', 'created_at': dt(c.get('created_at')) or now(),
            'archived_at': dt(c.get('archived_at')), 'updated_at': now(),
        }
        if self.dry:
            tid = -int(c['id'])
            self._dry_map[('campaigns', str(c['id']))] = ('qt_campaigns', tid)
        else:
            tid = self.insert('qt_campaigns', data)
            self.map_put('campaigns', c['id'], 'qt_campaigns', tid)
        self.camp_map[int(c['id'])] = tid
        return tid

    def migrate_campaigns(self):
        for c in rows(self.src, TABLES['campaigns']):
            self.match_or_create_campaign(c)
        self.stats['campaigns'] = len(self.camp_map)

    def round_status(self, r, has_exec, has_report, campaign_archived):
        if campaign_archived:
            return '已归档'
        if r.get('is_release') or has_report:
            return '已完成'
        if has_exec:
            return '测试中'
        return '准备中'

    def migrate_rounds(self):
        exec_rounds = {x['round_id'] for x in rows(self.src, TABLES['executions']) if x.get('round_id')}
        report_rounds = {x['round_id'] for x in rows(self.src, TABLES['reports']) if x.get('round_id')}
        archived = {int(c['id']) for c in rows(self.src, TABLES['campaigns'])
                    if (c.get('status') or 'active') == 'archived'}
        for r in rows(self.src, TABLES['rounds']):
            cid = self.camp_map.get(int(r.get('campaign_id') or 0))
            if not cid:
                self.problems.append('迭代 %s 找不到所属任务，已跳过' % r['id'])
                continue
            existing = one(self.dst, 'SELECT * FROM qt_rounds WHERE campaign_id=? AND iteration_no=? ORDER BY id LIMIT 1',
                           (cid, int(r.get('iteration_no') or 0)))
            if not existing:
                existing = one(self.dst, 'SELECT * FROM qt_rounds WHERE campaign_id=? AND name=? ORDER BY id LIMIT 1',
                               (cid, r.get('name') or ''))
            if existing:
                tid = existing['id']
                self.map_put('rounds', r['id'], 'qt_rounds', tid)
            else:
                status = self.round_status(r, int(r['id']) in exec_rounds, int(r['id']) in report_rounds,
                                           int(r.get('campaign_id') or 0) in archived)
                data = {
                    'campaign_id': cid, 'name': r.get('name') or ('迭代%s' % r['id']),
                    'description': r.get('description') or '', 'iteration_no': int(r.get('iteration_no') or 0),
                    'version_no': r.get('version_no') or '', 'is_release': 1 if r.get('is_release') else 0,
                    'start_date': r.get('start_date') or '', 'end_date': r.get('end_date') or '',
                    'status': status, 'conclusion': '', 'report_url': '', 'report_form': '',
                    'created_by': self.username(r.get('created_by')), 'created_at': dt(r.get('created_at')) or now(),
                    'completed_by': '', 'completed_at': dt(r.get('end_date')) if status in ('已完成', '已归档') else '',
                    'updated_at': now(),
                }
                tid = self.insert('qt_rounds', data) if not self.dry else -int(r['id'])
                self.map_put('rounds', r['id'], 'qt_rounds', tid)
            self.round_map[int(r['id'])] = int(tid)
        self.stats['rounds'] = len(self.round_map)

    def match_campaign_for_asset(self, legacy_cid):
        return 0 if not legacy_cid else self.camp_map.get(int(legacy_cid), 0)

    def migrate_requirements(self):
        for r in rows(self.src, TABLES['requirements']):
            cid = self.match_campaign_for_asset(r.get('campaign_id'))
            if r.get('campaign_id') and not cid:
                self.problems.append('需求 %s 找不到所属任务，已跳过' % r['id'])
                continue
            existing = one(self.dst, 'SELECT * FROM qt_requirements WHERE campaign_id=? AND code=? AND deleted_at IS NULL ORDER BY id LIMIT 1',
                           (cid, r.get('code') or '')) if (r.get('code') or '').strip() else None
            if not existing:
                existing = one(self.dst, 'SELECT * FROM qt_requirements WHERE campaign_id=? AND title=? AND deleted_at IS NULL ORDER BY id LIMIT 1',
                               (cid, r.get('title') or ''))
            if existing:
                tid = existing['id']
                self.map_put('requirements', r['id'], 'qt_requirements', tid)
            else:
                data = {
                    'campaign_id': cid, 'code': r.get('code') or '', 'title': r.get('title') or '',
                    'description': r.get('description') or '', 'priority': r.get('priority') or '中',
                    'req_type': r.get('req_type') or '', 'source': r.get('source') or '',
                    'system_type': r.get('system_type') or '', 'module': r.get('module') or '',
                    'developer': r.get('developer') or '', 'tester': r.get('tester') or '',
                    'acceptance': r.get('acceptance') or '', 'demand_no': '', 'demand_id': 0,
                    'deleted_at': dt(r.get('deleted_at')) or None, 'deleted_by': self.username(r.get('deleted_by')),
                    'created_at': dt(r.get('created_at')) or now(), 'updated_at': dt(r.get('updated_at')) or now(),
                }
                tid = self.insert('qt_requirements', data) if not self.dry else -int(r['id'])
                self.map_put('requirements', r['id'], 'qt_requirements', tid)
            self.req_map[int(r['id'])] = int(tid)
        self.stats['requirements'] = len(self.req_map)

    def migrate_points(self):
        for p in rows(self.src, TABLES['points']):
            cid = self.match_campaign_for_asset(p.get('campaign_id'))
            req_id = self.req_map.get(int(p.get('requirement_id') or 0), 0)
            existing = one(self.dst, 'SELECT * FROM qt_points WHERE campaign_id=? AND requirement_id=? AND title=? AND deleted_at IS NULL ORDER BY id LIMIT 1',
                           (cid, req_id, p.get('title') or ''))
            if existing:
                tid = existing['id']
                self.map_put('points', p['id'], 'qt_points', tid)
            else:
                data = {
                    'campaign_id': cid, 'code': p.get('code') or '', 'requirement_id': req_id,
                    'title': p.get('title') or '', 'design_method': p.get('design_method') or '',
                    'expected': p.get('expected') or '', 'deleted_at': dt(p.get('deleted_at')) or None,
                    'deleted_by': self.username(p.get('deleted_by')),
                    'created_at': dt(p.get('created_at')) or now(), 'updated_at': dt(p.get('updated_at')) or now(),
                }
                tid = self.insert('qt_points', data) if not self.dry else -int(p['id'])
                self.map_put('points', p['id'], 'qt_points', tid)
            self.point_map[int(p['id'])] = int(tid)
        self.stats['points'] = len(self.point_map)

    def migrate_cases(self):
        for c in rows(self.src, TABLES['cases']):
            cid = self.match_campaign_for_asset(c.get('campaign_id'))
            req_id = self.req_map.get(int(c.get('requirement_id') or 0), 0)
            point_id = self.point_map.get(int(c.get('test_point_id') or 0), 0)
            existing = one(self.dst, 'SELECT * FROM qt_cases WHERE campaign_id=? AND requirement_id=? AND title=? AND deleted_at IS NULL ORDER BY id LIMIT 1',
                           (cid, req_id, c.get('title') or ''))
            if existing:
                tid = existing['id']
                self.map_put('cases', c['id'], 'qt_cases', tid)
            else:
                data = {
                    'campaign_id': cid, 'code': c.get('code') or '', 'ref_code': c.get('ref_code') or '',
                    'title': c.get('title') or '', 'requirement_id': req_id, 'point_id': point_id,
                    'priority': c.get('priority') or '中', 'case_type': c.get('case_type') or '',
                    'test_env': c.get('test_env') or '', 'precondition': c.get('precondition') or '',
                    'steps': c.get('steps') or '', 'expected': c.get('expected') or '',
                    'review_status': c.get('review_status') or 'draft',
                    'final_reviewed_at': dt(c.get('final_reviewed_at')) or None,
                    'deleted_at': dt(c.get('deleted_at')) or None, 'deleted_by': self.username(c.get('deleted_by')),
                    'created_at': dt(c.get('created_at')) or now(), 'updated_at': dt(c.get('updated_at')) or now(),
                }
                tid = self.insert('qt_cases', data) if not self.dry else -int(c['id'])
                self.map_put('cases', c['id'], 'qt_cases', tid)
            self.case_map[int(c['id'])] = int(tid)
        self.stats['cases'] = len(self.case_map)

    # ---------------- 阶段 2：范围 / 执行 / 缺陷 ----------------
    def migrate_scope(self):
        n = 0
        for x in rows(self.src, TABLES['iter_reqs']):
            rid = self.round_map.get(int(x.get('round_id') or 0))
            req_id = self.req_map.get(int(x.get('requirement_id') or 0))
            if not rid or not req_id:
                continue
            if self.dry:
                n += 1
                continue
            self.dst.execute('INSERT INTO qt_iter_reqs(round_id, requirement_id, covered, updated_at) VALUES (?,?,?,?) '
                             'ON CONFLICT(round_id, requirement_id) DO UPDATE SET covered=excluded.covered, updated_at=excluded.updated_at',
                             (rid, req_id, 1 if x.get('covered', True) else 0, dt(x.get('updated_at')) or now()))
            n += 1
        self.stats['iter_reqs'] = n
        n = 0
        for x in rows(self.src, TABLES['iter_cases']):
            rid = self.round_map.get(int(x.get('round_id') or 0))
            case_id = self.case_map.get(int(x.get('case_id') or 0))
            if not rid or not case_id:
                continue
            if not self.dry:
                self.dst.execute('INSERT INTO qt_iter_cases(round_id, case_id, created_at) VALUES (?,?,?) '
                                 'ON CONFLICT(round_id, case_id) DO NOTHING',
                                 (rid, case_id, dt(x.get('created_at')) or now()))
            n += 1
        self.stats['iter_cases'] = n
        n = 0
        for x in rows(self.src, TABLES['exclusions']):
            rid = self.round_map.get(int(x.get('round_id') or 0))
            case_id = self.case_map.get(int(x.get('case_id') or 0))
            if not rid or not case_id:
                continue
            if not self.dry:
                self.dst.execute('INSERT INTO qt_iter_exclusions(round_id, case_id, created_at) VALUES (?,?,?) '
                                 'ON CONFLICT(round_id, case_id) DO NOTHING',
                                 (rid, case_id, dt(x.get('created_at')) or now()))
            n += 1
        self.stats['exclusions'] = n

    def migrate_executions(self):
        n = 0
        for e in rows(self.src, TABLES['executions']):
            rid = self.round_map.get(int(e.get('round_id') or 0))
            case_id = self.case_map.get(int(e.get('case_id') or 0))
            if not rid or not case_id:
                continue
            existing = one(self.dst, 'SELECT * FROM qt_executions WHERE round_id=? AND case_id=?', (rid, case_id))
            data = {
                'round_id': rid, 'case_id': case_id, 'result': e.get('result') or 'notrun',
                'actual': e.get('actual') or '', 'executor': e.get('executor') or '',
                'exec_date': e.get('exec_date') or '', 'bug_no': e.get('bug_no') or '',
                'defect_status': e.get('defect_status') or '待修复', 'remark': e.get('remark') or '',
                'updated_at': dt(e.get('updated_at')) or now(),
            }
            if existing:
                tid = existing['id']
                if not self.dry:
                    self.update('qt_executions', tid, data)
            else:
                tid = self.insert('qt_executions', data) if not self.dry else -int(e['id'])
            self.map_put('executions', e['id'], 'qt_executions', tid)
            self.exec_map[int(e['id'])] = int(tid)
            n += 1
        self.stats['executions'] = n

    def mapped_defect_no(self, raw):
        raw = str(raw or '').strip()
        if not raw:
            return ''
        digits = ''.join(ch for ch in raw.split('-')[-1] if ch.isdigit())
        old_id = int(digits) if digits else 0
        new_id = self.defect_map.get(old_id)
        return 'BUG-%04d' % (new_id or old_id) if (new_id or old_id) else raw

    def migrate_defects(self):
        n = 0
        for d in rows(self.src, TABLES['defects']):
            cid = self.match_campaign_for_asset(d.get('campaign_id'))
            rid = self.round_map.get(int(d.get('round_id') or 0), 0)
            req_id = self.req_map.get(int(d.get('requirement_id') or 0), 0)
            point_id = self.point_map.get(int(d.get('test_point_id') or 0), 0)
            case_id = self.case_map.get(int(d.get('case_id') or 0), 0)
            exec_id = self.exec_map.get(int(d.get('exec_id') or 0), 0)
            existing = one(self.dst, 'SELECT id FROM qt_defects WHERE campaign_id=? AND COALESCE(round_id,0)=? '
                           'AND COALESCE(case_id,0)=? AND COALESCE(exec_id,0)=? AND description=? ORDER BY id LIMIT 1',
                           (cid, rid, case_id, exec_id, d.get('description') or ''))
            data = {
                'campaign_id': cid, 'round_id': rid, 'requirement_id': req_id, 'case_id': case_id,
                'point_id': point_id, 'description': d.get('description') or '',
                'zentao_url': d.get('zentao_url') or '', 'status': d.get('status') or '待修复',
                'exec_id': exec_id, 'created_by': self.username(d.get('created_by')),
                'created_at': dt(d.get('created_at')) or now(), 'updated_at': dt(d.get('updated_at')) or now(),
            }
            tid = existing['id'] if existing else (self.insert('qt_defects', data) if not self.dry else -int(d['id']))
            self.map_put('defects', d['id'], 'qt_defects', tid)
            self.defect_map[int(d['id'])] = int(tid)
            n += 1
        self.stats['defects'] = n

    def migrate_defect_mutes(self):
        n = 0
        for x in rows(self.src, TABLES['defect_deletions']):
            desc = (x.get('description') or '').strip()
            if not desc:
                continue
            exec_id = x.get('exec_id') or 0
            e = one(self.src, 'SELECT * FROM %s WHERE id=?' % TABLES['executions'], (exec_id,)) if exec_id else None
            rid = self.round_map.get(int((e or {}).get('round_id') or 0), 0)
            cid = 0
            if rid:
                rr = one(self.dst, 'SELECT campaign_id FROM qt_rounds WHERE id=?', (rid,))
                cid = (rr or {}).get('campaign_id') or 0
            if not cid:
                continue
            if not self.dry:
                self.dst.execute('INSERT INTO qt_defect_mute_rules(campaign_id, description, round_id, created_by, created_at) '
                                 'VALUES (?,?,?,?,?) ON CONFLICT(campaign_id, description) DO NOTHING',
                                 (cid, desc, rid, self.username(x.get('deleted_by')), dt(x.get('deleted_at')) or now()))
            n += 1
        self.stats['defect_mutes'] = n

    # ---------------- 阶段 3：转测单 / 报告 / 产物 ----------------
    def migrate_transfers(self):
        n = 0
        for t in rows(self.src, TABLES['transfers']):
            rid = self.round_map.get(int(t.get('round_id') or 0))
            if not rid:
                continue
            def map_ids(raw):
                try:
                    vs = json.loads(raw or '[]')
                except Exception:
                    vs = []
                return json.dumps([self.req_map.get(int(v), 0) for v in vs if str(v).isdigit() and self.req_map.get(int(v))])
            def map_defects(raw):
                try:
                    vs = json.loads(raw or '[]')
                except Exception:
                    vs = []
                out = [self.mapped_defect_no(v) for v in vs]
                return json.dumps([v for v in out if v], ensure_ascii=False)
            new_ids = map_ids(t.get('new_feature_req_ids'))
            basic_ids = map_ids(t.get('basic_feature_req_ids'))
            reg_nos = map_defects(t.get('regression_defect_nos'))
            def parse_sections(text):
                sec = {'协议栈': [], '物理层': [], '平台': [], '未分领域': []}
                current = '未分领域'
                for raw in (text or '').splitlines():
                    line = raw.strip()
                    if not line:
                        continue
                    m = re.match(r'^【\s*(.+?)\s*】$', line)
                    if m and m.group(1) in sec:
                        current = m.group(1)
                        continue
                    line = re.sub(r'^\s*(?:\d+\s*[.、)]|[-*•])\s*', '', line).strip()
                    if line:
                        sec[current].append(line)
                return sec
            sections = {
                'new_features': parse_sections(t.get('new_features')),
                'regression_defects': parse_sections(t.get('regression_defects')),
                'basic_features': parse_sections(t.get('basic_features')),
                'focus_points': parse_sections(t.get('focus_points')),
            }
            data = {
                'round_id': rid, 'software_version': t.get('software_version') or '',
                'hw_sn': t.get('hw_sn') or '', 'download_url': t.get('download_url') or '',
                'product_manager': t.get('product_manager') or '', 'test_manager': t.get('test_manager') or '',
                'new_features': t.get('new_features') or '', 'new_feature_req_ids': new_ids,
                'regression_defects': t.get('regression_defects') or '', 'regression_defect_nos': reg_nos,
                'basic_features': t.get('basic_features') or '', 'basic_feature_req_ids': basic_ids,
                'focus_points': t.get('focus_points') or '', 'sections_json': json.dumps(sections, ensure_ascii=False),
                'updated_by': self.username(t.get('updated_by')), 'updated_at': dt(t.get('updated_at')) or now(),
            }
            if self.dry:
                n += 1
                continue
            old = one(self.dst, 'SELECT id FROM qt_transfers WHERE round_id=?', (rid,))
            if old:
                self.update('qt_transfers', old['id'], data)
            else:
                self.insert('qt_transfers', data)
            n += 1
        self.stats['transfers'] = n

    def migrate_reports(self):
        n = 0
        for r in rows(self.src, TABLES['reports']):
            rid = self.round_map.get(int(r.get('round_id') or 0))
            if not rid:
                continue
            if not self.dry:
                old = one(self.dst, 'SELECT id FROM qt_reports WHERE round_id=? AND title=? AND COALESCE(url,"")=? ORDER BY id LIMIT 1',
                          (rid, r.get('title') or '', r.get('url') or ''))
                if not old:
                    self.insert('qt_reports', {
                        'round_id': rid, 'title': r.get('title') or '', 'url': r.get('url') or '',
                        'uploaded_by': self.username(r.get('uploaded_by')),
                        'uploaded_at': dt(r.get('uploaded_at')) or now(),
                    })
            n += 1
        self.stats['reports'] = n

    def migrate_report_drafts(self):
        n = 0
        for d in rows(self.src, TABLES['report_drafts']):
            rid = self.round_map.get(int(d.get('round_id') or 0))
            if not rid:
                continue
            form = {k: d.get(k) or '' for k in ('report_title', 'product_name', 'writer', 'reviewer',
                                                'approver', 'env_desc', 'conclusion', 'risks', 'remark')}
            if not self.dry:
                self.dst.execute('UPDATE qt_rounds SET report_form=?, updated_at=? WHERE id=?',
                                 (json.dumps(form, ensure_ascii=False), now(), rid))
            n += 1
        self.stats['report_drafts'] = n

    def migrate_reviewers(self):
        n = 0
        for r in rows(self.src, TABLES['reviewers']):
            case_id = self.case_map.get(int(r.get('case_id') or 0))
            if not case_id:
                continue
            reviewer = self.username(r.get('reviewer_id'))
            if self.dry:
                n += 1
                continue
            old = one(self.dst, 'SELECT id FROM qt_case_reviewers WHERE case_id=? AND reviewer=? ORDER BY id LIMIT 1',
                      (case_id, reviewer))
            data = {'case_id': case_id, 'reviewer': reviewer, 'decision': r.get('decision') or 'pending',
                    'remark': r.get('remark') or '', 'reviewed_at': dt(r.get('reviewed_at')) or None,
                    'created_at': dt(r.get('created_at')) or now()}
            if old:
                self.update('qt_case_reviewers', old['id'], data)
            else:
                self.insert('qt_case_reviewers', data)
            n += 1
        self.stats['case_reviewers'] = n
        n = 0
        for r in rows(self.src, TABLES['review_logs']):
            case_id = self.case_map.get(int(r.get('case_id') or 0))
            if not case_id:
                continue
            if not self.dry:
                operator = self.username(r.get('operator_id'))
                created = dt(r.get('created_at')) or now()
                old = one(self.dst, 'SELECT 1 FROM qt_case_review_logs WHERE case_id=? AND action=? AND operator=? AND created_at=?',
                          (case_id, r.get('action') or '', operator, created))
                if not old:
                    self.insert('qt_case_review_logs', {
                        'case_id': case_id, 'action': r.get('action') or '',
                        'operator': operator, 'remark': r.get('remark') or '', 'created_at': created,
                    })
            n += 1
        self.stats['case_review_logs'] = n

    def migrate_exec_attachments(self):
        n = 0
        src_dir = os.path.join(self.src_uploads, 'executions')
        for a in rows(self.src, TABLES['exec_attachments']):
            exec_id = self.exec_map.get(int(a.get('exec_id') or 0))
            if not exec_id:
                continue
            old = one(self.dst, 'SELECT 1 FROM qt_exec_attachments WHERE exec_id=? AND original_name=? AND size=? LIMIT 1',
                      (exec_id, a.get('original_name') or '', a.get('size') or 0))
            if old:
                n += 1
                continue
            stored = a.get('stored_name') or ''
            src = os.path.join(src_dir, stored)
            subdir = os.path.join('executions', str(exec_id))
            stored_new, size, digest = self.copy_file(src, subdir, a.get('original_name') or stored)
            if not stored_new:
                self.problems.append('执行附件缺失：%s' % src)
                continue
            if not self.dry:
                self.insert('qt_exec_attachments', {
                    'exec_id': exec_id, 'file_name': a.get('file_name') or a.get('original_name') or stored,
                    'original_name': a.get('original_name') or stored, 'stored_name': stored_new,
                    'size': size or a.get('size') or 0, 'created_at': dt(a.get('created_at')) or now(),
                })
            n += 1
        # 历史单附件字段
        for e in rows(self.src, TABLES['executions']):
            legacy = (e.get('attachment_path') or '').strip()
            if not legacy:
                continue
            exec_id = self.exec_map.get(int(e['id']))
            if not exec_id:
                continue
            exists = one(self.dst, 'SELECT 1 FROM qt_exec_attachments WHERE exec_id=? AND original_name=?',
                         (exec_id, e.get('attachment_name') or legacy))
            if exists:
                continue
            src = os.path.join(src_dir, legacy)
            stored_new, size, digest = self.copy_file(src, os.path.join('executions', str(exec_id)),
                                                      e.get('attachment_name') or legacy)
            if not stored_new:
                self.problems.append('历史单附件缺失：%s' % src)
                continue
            if not self.dry:
                self.insert('qt_exec_attachments', {
                    'exec_id': exec_id, 'file_name': e.get('attachment_name') or legacy,
                    'original_name': e.get('attachment_name') or legacy, 'stored_name': stored_new,
                    'size': size, 'created_at': now(),
                })
            n += 1
        self.stats['exec_attachments'] = n

    def migrate_artifacts(self):
        n = 0
        src_dir = os.path.join(self.src_uploads, 'releases')
        for a in rows(self.src, TABLES['artifacts']):
            cid = self.match_campaign_for_asset(a.get('campaign_id'))
            rid = self.round_map.get(int(a.get('round_id') or 0), 0) if a.get('round_id') else 0
            if not cid:
                continue
            old = one(self.dst, 'SELECT * FROM qt_artifacts WHERE campaign_id=? AND COALESCE(round_id,0)=? '
                      'AND category=? AND file_name=? AND size=? ORDER BY id LIMIT 1',
                      (cid, rid, a.get('category') or '发布版本包', a.get('file_name') or '', a.get('size') or 0))
            if old:
                self.map_put('artifacts', a['id'], 'qt_artifacts', old['id'])
                n += 1
                continue
            src = os.path.join(src_dir, a.get('stored_name') or '')
            subdir = os.path.join('artifacts', str(cid), str(rid) if rid else '')
            stored_new, size, digest = self.copy_file(src, subdir, a.get('file_name') or a.get('stored_name'))
            if not stored_new:
                self.problems.append('发布产物缺失：%s' % src)
                continue
            if self.dry:
                n += 1
                continue
            old = one(self.dst, 'SELECT id FROM qt_artifacts WHERE campaign_id=? AND round_id=? AND stored_name=?',
                      (cid, rid, stored_new))
            if old:
                aid = old['id']
            else:
                aid = self.insert('qt_artifacts', {
                    'campaign_id': cid, 'round_id': rid, 'category': a.get('category') or '发布版本包',
                    'title': a.get('file_name') or '', 'file_name': a.get('file_name') or '',
                    'stored_name': stored_new, 'size': size or a.get('size') or 0, 'note': '经典版迁移',
                    'uploaded_by': self.username(a.get('uploaded_by')),
                    'uploaded_at': dt(a.get('uploaded_at')) or now(),
                })
            self.map_put('artifacts', a['id'], 'qt_artifacts', aid)
            n += 1
        self.stats['artifacts'] = n

    def migrate_campaign_reports(self):
        n = 0
        src_dir = os.path.join(self.src_uploads, 'overall_reports')
        for a in rows(self.src, TABLES['campaign_reports']):
            cid = self.match_campaign_for_asset(a.get('campaign_id'))
            if not cid:
                continue
            src = os.path.join(src_dir, a.get('file_name') or '')
            fn = a.get('file_name') or ('overall_%s.html' % a['id'])
            old = one(self.dst, 'SELECT id FROM qt_campaign_reports WHERE campaign_id=? AND title=? AND file_name=? ORDER BY id LIMIT 1',
                      (cid, a.get('title') or fn, fn))
            if old:
                self.map_put('campaign_reports', a['id'], 'qt_campaign_reports', old['id'])
                n += 1
                continue
            stored_new, size, digest = self.copy_file(src, os.path.join('legacy_reports', str(cid)), fn)
            if not stored_new:
                self.problems.append('总体报告缺失：%s' % src)
                continue
            if self.dry:
                n += 1
                continue
            aid = self.insert('qt_artifacts', {
                'campaign_id': cid, 'round_id': 0, 'category': '测试报告', 'title': a.get('title') or fn,
                'file_name': fn, 'stored_name': stored_new, 'size': size, 'note': '经典版历史总体报告',
                'uploaded_by': self.username(a.get('generated_by')),
                'uploaded_at': dt(a.get('generated_at')) or now(),
            })
            self.insert('qt_campaign_reports', {
                'campaign_id': cid, 'title': a.get('title') or fn, 'file_name': fn,
                'stored_name': stored_new, 'artifact_id': aid, 'size': size,
                'generated_by': self.username(a.get('generated_by')),
                'generated_at': dt(a.get('generated_at')) or now(),
            })
            self.map_put('campaign_reports', a['id'], 'qt_campaign_reports', aid)
            n += 1
        self.stats['campaign_reports'] = n

    def migrate_release_notes(self):
        n = 0
        src_dir = os.path.join(self.src_uploads, 'release_notes')
        for a in rows(self.src, TABLES['release_notes']):
            cid = self.match_campaign_for_asset(a.get('campaign_id'))
            if not cid:
                continue
            src = os.path.join(src_dir, a.get('file_name') or '')
            fn = a.get('file_name') or ('release_%s.html' % a['id'])
            old = one(self.dst, 'SELECT id FROM qt_release_notes WHERE campaign_id=? AND title=? AND file_name=? ORDER BY id LIMIT 1',
                      (cid, a.get('title') or fn, fn))
            if old:
                self.map_put('release_notes', a['id'], 'qt_release_notes', old['id'])
                n += 1
                continue
            stored_new, size, digest = self.copy_file(src, os.path.join('legacy_release_notes', str(cid)), fn)
            if not stored_new:
                self.problems.append('发布说明缺失：%s' % src)
                continue
            if self.dry:
                n += 1
                continue
            aid = self.insert('qt_artifacts', {
                'campaign_id': cid, 'round_id': 0, 'category': '发布说明', 'title': a.get('title') or fn,
                'file_name': fn, 'stored_name': stored_new, 'size': size, 'note': '经典版历史发布说明',
                'uploaded_by': self.username(a.get('generated_by')),
                'uploaded_at': dt(a.get('generated_at')) or now(),
            })
            self.insert('qt_release_notes', {
                'campaign_id': cid, 'title': a.get('title') or fn, 'file_name': fn,
                'stored_name': stored_new, 'artifact_id': aid, 'size': size,
                'generated_by': self.username(a.get('generated_by')),
                'generated_at': dt(a.get('generated_at')) or now(),
            })
            self.map_put('release_notes', a['id'], 'qt_release_notes', aid)
            n += 1
        self.stats['release_notes'] = n

    def migrate_release_note_drafts(self):
        n = 0
        for d in rows(self.src, TABLES['release_note_drafts']):
            cid = self.match_campaign_for_asset(d.get('campaign_id'))
            if not cid:
                continue
            overview = d.get('overview') or ''
            if d.get('optimizations'):
                overview += ('\n\n优化项：' + d.get('optimizations'))
            incompat = d.get('incompatibles') or ''
            if d.get('known_issues'):
                incompat += ('\n\n已知问题：' + d.get('known_issues'))
            upgrade = d.get('upgrade_notes') or ''
            if d.get('acquire_info'):
                upgrade += ('\n\n版本获取：' + d.get('acquire_info'))
            data = {
                'campaign_id': cid, 'version_type': d.get('version_type') or '正式版',
                'release_scope': d.get('release_scope') or '', 'overview': overview,
                'incompatibles': incompat, 'upgrade_notes': upgrade,
                'support_info': d.get('support_info') or '',
                'updated_by': self.username(d.get('updated_by')),
                'updated_at': dt(d.get('updated_at')) or now(),
            }
            if not self.dry:
                self.dst.execute('INSERT INTO qt_release_note_drafts(campaign_id, version_type, release_scope, overview, '
                                 'incompatibles, upgrade_notes, support_info, updated_by, updated_at) '
                                 'VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(campaign_id) DO UPDATE SET '
                                 'version_type=excluded.version_type, release_scope=excluded.release_scope, '
                                 'overview=excluded.overview, incompatibles=excluded.incompatibles, '
                                 'upgrade_notes=excluded.upgrade_notes, support_info=excluded.support_info, '
                                 'updated_by=excluded.updated_by, updated_at=excluded.updated_at',
                                 tuple(data[k] for k in ('campaign_id', 'version_type', 'release_scope', 'overview',
                                                         'incompatibles', 'upgrade_notes', 'support_info',
                                                         'updated_by', 'updated_at')))
            n += 1
        self.stats['release_note_drafts'] = n

    def migrate_feedbacks(self):
        n = 0
        for f in rows(self.src, TABLES['feedbacks']):
            old = one(self.dst, 'SELECT 1 FROM qt_feedbacks WHERE content=? AND created_at=? LIMIT 1',
                      (f.get('content') or '', dt(f.get('created_at')) or ''))
            if old:
                n += 1
                continue
            if not self.dry:
                self.insert('qt_feedbacks', {
                    'campaign_id': 0, 'round_id': 0, 'category': f.get('category') or '使用问题',
                    'content': f.get('content') or '', 'page_path': f.get('page_path') or '',
                    'contact': f.get('contact') or '', 'status': f.get('status') or '待处理',
                    'reply': f.get('reply') or '', 'created_by': self.username(f.get('created_by')),
                    'replied_by': self.username(f.get('replied_by')),
                    'replied_at': dt(f.get('replied_at')) or None,
                    'created_at': dt(f.get('created_at')) or now(), 'updated_at': now(),
                })
            n += 1
        self.stats['feedbacks'] = n

    def fill_case_snapshots(self):
        if self.dry:
            return
        for r in rows(self.dst, 'qt_rounds'):
            if (r.get('case_snapshot') or '').strip():
                continue
            ids = [x['case_id'] for x in rows(self.dst, 'qt_iter_cases')
                   if x['round_id'] == r['id']]
            if ids:
                self.dst.execute('UPDATE qt_rounds SET case_snapshot=? WHERE id=?',
                                 (json.dumps(ids, ensure_ascii=False), r['id']))
        self.stats['case_snapshot_rounds'] = one(self.dst, 'SELECT COUNT(*) c FROM qt_rounds WHERE COALESCE(case_snapshot,"")!=""')['c']

    # ---------------- 对账 ----------------
    def reconcile(self):
        report = {
            'generated_at': now(), 'source_db': self.src_path, 'target_db': self.dst_path,
            'source_sha256_before': self.src_hash_before, 'source_sha256_after': sha256_file(self.src_path),
            'dry_run': self.dry, 'backup_db': self.backup_db, 'backup_uploads': self.backup_uploads,
            'stats': self.stats, 'problems': self.problems,
            'attachment_count': len(self.attachment_manifest),
            'attachments_sha256_ok': 0, 'attachments_sha256_bad': 0,
            'target_counts': {}, 'source_counts': {},
        }
        for src_table in TABLES.values():
            report['source_counts'][src_table] = len(rows(self.src, src_table)) if table_exists(self.src, src_table) else 0
        for t in ('qt_campaigns', 'qt_rounds', 'qt_requirements', 'qt_points', 'qt_cases',
                  'qt_executions', 'qt_defects', 'qt_transfers', 'qt_reports',
                  'qt_exec_attachments', 'qt_artifacts', 'qt_campaign_reports', 'qt_release_notes',
                  'qt_defect_mute_rules', 'qt_feedbacks'):
            report['target_counts'][t] = (one(self.dst, 'SELECT COUNT(*) c FROM %s' % t)['c']
                                          if table_exists(self.dst, t) else 0)
        for a in (self.attachment_manifest if not self.dry else []):
            p = os.path.join(self.dst_uploads, a['target'])
            if os.path.exists(p) and sha256_file(p) == a['sha256']:
                report['attachments_sha256_ok'] += 1
            else:
                report['attachments_sha256_bad'] += 1
                self.problems.append('附件 SHA256 校验失败：%s' % p)
        # 业务口径对账：每个任务的转测单/需求/用例/执行与源库映射数量
        checks = []
        for c in rows(self.src, TABLES['campaigns']):
            tid = self.camp_map.get(int(c['id']))
            if not tid:
                continue
            checks.append({
                'source_campaign': c.get('name'), 'target_campaign_id': tid,
                'source_rounds': len([r for r in rows(self.src, TABLES['rounds']) if r.get('campaign_id') == c['id']]),
                'target_rounds': one(self.dst, 'SELECT COUNT(*) c FROM qt_rounds WHERE campaign_id=?', (tid,))['c'],
                'source_requirements': len([r for r in rows(self.src, TABLES['requirements']) if r.get('campaign_id') == c['id']]),
                'target_requirements': one(self.dst, 'SELECT COUNT(*) c FROM qt_requirements WHERE campaign_id=? AND deleted_at IS NULL', (tid,))['c'],
                'source_cases': len([r for r in rows(self.src, TABLES['cases']) if r.get('campaign_id') == c['id']]),
                'target_cases': one(self.dst, 'SELECT COUNT(*) c FROM qt_cases WHERE campaign_id=? AND deleted_at IS NULL', (tid,))['c'],
            })
        report['campaign_checks'] = checks
        report['source_unchanged'] = report['source_sha256_before'] == report['source_sha256_after']
        out = self.args.report or os.path.join(os.path.dirname(self.dst_path),
                                               'quality_testing_convert_report_%s.json' % datetime.now().strftime('%Y%m%d_%H%M%S'))
        with open(out, 'w', encoding='utf-8') as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print('\n[reconcile] 报告：%s' % out)
        print('[reconcile] 源库未改变：%s' % report['source_unchanged'])
        print('[reconcile] 附件 SHA256：OK %d / BAD %d' % (report['attachments_sha256_ok'], report['attachments_sha256_bad']))
        if self.problems:
            print('[reconcile] 问题 %d 条，详见报告' % len(self.problems))
        return report

    # ---------------- 主流程 ----------------
    def run(self):
        self.src_hash_before = sha256_file(self.src_path)
        self.open()
        self.backup()
        self.migrate_users()
        self.migrate_campaigns()
        self.migrate_rounds()
        self.migrate_requirements()
        self.migrate_points()
        self.migrate_cases()
        self.migrate_scope()
        self.migrate_executions()
        self.migrate_defects()
        self.migrate_defect_mutes()
        self.migrate_transfers()
        self.migrate_reports()
        self.migrate_report_drafts()
        self.migrate_reviewers()
        self.migrate_exec_attachments()
        self.migrate_artifacts()
        self.migrate_campaign_reports()
        self.migrate_release_notes()
        self.migrate_release_note_drafts()
        self.migrate_feedbacks()
        self.fill_case_snapshots()
        if not self.dry:
            self.dst.commit()
        report = self.reconcile()
        if not self.dry:
            self.dst.close()
        self.src.close()
        return report


def rollback(args):
    target = os.path.abspath(args.target)
    snap = os.path.abspath(args.rollback)
    if not os.path.isfile(snap):
        raise SystemExit('快照不存在：%s' % snap)
    if not os.path.isfile(target):
        raise SystemExit('目标库不存在：%s' % target)
    bdir = os.path.dirname(snap)
    current = os.path.join(bdir, 'quality_testing_before_rollback_%s.db' % datetime.now().strftime('%Y%m%d_%H%M%S'))
    shutil.copy2(target, current)
    shutil.copy2(snap, target)
    print('[rollback] 当前库已另存：%s' % current)
    print('[rollback] 已恢复快照：%s -> %s' % (snap, target))
    print('[rollback] 附件目录未删除；如需完全回退，请同时解压对应 uploads 快照。')


def main():
    p = argparse.ArgumentParser(description='经典版 -> 原生部门测试数据转换器')
    p.add_argument('--source', default='', help='经典版 SQLite 库（--rollback 时不需要）')
    p.add_argument('--target', required=True, help='原生 quality_testing SQLite 库')
    p.add_argument('--source-uploads', default='', help='经典版上传根目录（含 executions/releases）')
    p.add_argument('--target-uploads', default='', help='原生上传根目录（quality_testing_uploads）')
    p.add_argument('--backup-dir', default='', help='快照目录，默认目标库同目录 quality_testing_backups')
    p.add_argument('--report', default='', help='对账报告输出路径')
    p.add_argument('--default-product-code', default='LEGACY', help='经典任务缺产品编码时的默认值')
    p.add_argument('--dry-run', action='store_true', help='只读演练，不写目标库')
    p.add_argument('--rollback', default='', help='恢复到指定快照（与 --target 一起使用）')
    args = p.parse_args()
    if args.rollback:
        rollback(args)
        return
    if not args.source:
        raise SystemExit('缺少 --source（经典版 SQLite 库）')
    report = Converter(args).run()
    if report['attachments_sha256_bad'] or not report['source_unchanged']:
        sys.exit(2)


if __name__ == '__main__':
    main()
