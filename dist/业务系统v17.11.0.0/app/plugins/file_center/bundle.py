# -*- coding: utf-8 -*-
"""版本测试报告 + 发布资料包。

评审稿：版本进入“待发布评审”时生成，供发布评审使用。
终稿：评审通过并发布后生成，冻结，不再覆盖。
"""
import csv
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import zipfile
from datetime import datetime, timedelta

from .db import abspath, app_root, connect, ensure_schema, event, json_load, now, rel, release_root, safe_json
from .report import build_data, build_docx, render_html
from . import docx_builder
from .sources import DEPT_DB, _ro, _rows, _dept_file, _dept_report_file, _dept_exec_file

VERSION_DB = 'data/version_plan.db'
_BUNDLE_LOCK = threading.RLock()
SAFE = re.compile(r'[\\/:*?"<>|\r\n]+')


def _clean(name, limit=120):
    s = SAFE.sub('_', (name or '').strip()) or '未命名'
    return s[:limit]


def _sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)
    return path


def _write_bytes(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data)
    return path


def _copy(src, dest_dir, name, role, items, missing, source_url='', file_id=0, note='', required=True):
    name = _clean(name)
    dest = os.path.join(dest_dir, name)
    os.makedirs(dest_dir, exist_ok=True)
    # 同名文件加序号，绝不覆盖
    if os.path.exists(dest):
        base, ext = os.path.splitext(name)
        i = 2
        while os.path.exists(dest):
            dest = os.path.join(dest_dir, '%s_%d%s' % (base, i, ext))
            i += 1
    if src and os.path.isfile(src):
        shutil.copy2(src, dest)
        item = {'role': role, 'path': rel(dest), 'sha256': _sha(dest), 'size': os.path.getsize(dest),
                'status': 'ok', 'source_url': source_url, 'file_id': file_id, 'note': note,
                'name': os.path.basename(dest)}
        items.append(item)
        return item
    item = {'role': role, 'path': '', 'sha256': '', 'size': 0, 'status': 'missing',
            'source_url': source_url, 'file_id': file_id, 'note': note, 'name': name}
    items.append(item)
    if required or role in ('测试报告', '测试产物', '执行附件', '版本文件'):
        missing.append('%s（%s）' % (name, note or role))
    return item


def _csv(path, headers, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(headers)
        for r in rows:
            w.writerow(r)
    return path


def _notes_html(report):
    scope = report['scope']
    content = report['release_note_html'] or '未填写版本说明。'
    return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>%s %s 版本说明</title>
<style>body{font:14px/1.8 "Microsoft YaHei",Arial,sans-serif;color:#172033;max-width:900px;margin:40px auto;padding:0 24px}
h1{font-size:26px;margin-bottom:4px}.sub{color:#5b6884;margin-bottom:24px}
table{border-collapse:collapse;width:100%%;margin:12px 0}td,th{border:1px solid #dfe6f2;padding:7px 10px;text-align:left;vertical-align:top}
th{background:#f6f8fd;width:130px}.note{background:#f8faff;border-left:4px solid #2457d6;padding:12px 16px;margin:18px 0}
pre{white-space:pre-wrap;font:inherit;margin:0}</style></head><body>
<h1>%s %s 版本说明</h1><div class="sub">报告编号 %s · 生成 %s</div>
<table><tr><th>产品</th><td>%s（%s）</td></tr><tr><th>版本</th><td>%s</td></tr>
<tr><th>版本类型</th><td>%s</td></tr><tr><th>计划发布</th><td>%s</td></tr>
<tr><th>涉及模块</th><td>%s</td></tr><tr><th>升级路径</th><td>%s</td></tr>
<tr><th>回滚方案</th><td>%s</td></tr></table>
<div class="note"><pre>%s</pre></div>
<div class="sub">本说明由资料中心随版本测试报告一并归档；评审通过后与版本文件组成完整发布资料包。</div>
</body></html>""" % (report['product_code'], report['version_no'], report['product_code'], report['version_no'],
                     report['report_no'], report['generated_at'],
                     html_escape(report['product_name']), html_escape(report['product_code']),
                     html_escape(report['version_no']), html_escape(report['vtype'] or '未填写'),
                     html_escape(scope.get('release_date') or '未填写'), html_escape(scope.get('modules') or '未填写'),
                     html_escape(scope.get('upgrade_path') or '未填写'), html_escape(scope.get('rollback_plan') or '未填写'),
                     content)


def html_escape(s):
    import html
    return html.escape(s or '')


def _notes_docx(report):
    blocks = [
        ('title', '%s %s 版本说明' % (report['product_code'], report['version_no'])),
        ('subtitle', '发布评审资料 · 生成 %s' % report['generated_at']),
        ('kv', [['产品', '%s（%s）' % (report['product_name'], report['product_code'])],
                ['版本', report['version_no']], ['版本类型', report['vtype'] or '未填写'],
                ['计划发布', report['scope'].get('release_date') or '未填写'],
                ['涉及模块', report['scope'].get('modules') or '未填写'],
                ['升级路径', report['scope'].get('upgrade_path') or '未填写'],
                ['回滚方案', report['scope'].get('rollback_plan') or '未填写']]),
        ('h1', '版本说明'),
        ('p', report['release_note'] or '未填写版本说明。'),
    ]
    return docx_builder.build('%s %s 版本说明' % (report['product_code'], report['version_no']), blocks)


def _previous_bundle_dirs(product, version, current_no):
    """已生成资料的稳定副本：终稿重建时，原始上传文件可能已被迁移/清理，
    评审稿里已归档的同一份证据仍然是有效事实源，应优先复用。"""
    try:
        con = sqlite3.connect(abspath('data/file_center.db'), timeout=10)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT bundle_no FROM fc_bundles WHERE product_code=? AND version_no=? "
            "AND bundle_no<>? AND status IN ('review','incomplete','frozen','stale') "
            "ORDER BY CASE phase WHEN 'review' THEN 0 ELSE 1 END, id DESC",
            (product or '', version or '', current_no or '')).fetchall()
        con.close()
    except Exception:
        return []
    out = []
    for r in rows:
        d = os.path.join(release_root(), _clean(product, 40), _clean(version, 40), r['bundle_no'])
        if os.path.isdir(d):
            out.append(d)
    return out


def _previous_file(dirs, subdir, names, occurrence=0):
    """按原文件名（含同名 _2 序号）在历史资料包里找回已归档副本。"""
    for d in dirs:
        base = os.path.join(d, subdir)
        if not os.path.isdir(base):
            continue
        for raw in names:
            name = os.path.basename((raw or '').replace('\\', '/'))
            if not name:
                continue
            variants = [name]
            stem, ext = os.path.splitext(name)
            if occurrence:
                variants.insert(0, '%s_%d%s' % (stem, occurrence + 1, ext))
            for v in variants:
                p = os.path.join(base, v)
                if os.path.isfile(p):
                    return p
    return ''


def _dept_report_path(report_id):
    try:
        con = _ro(DEPT_DB)
        row = con.execute('SELECT * FROM qt_reports WHERE id=?', (report_id,)).fetchone()
        con.close()
        if not row:
            return ''
        return _dept_report_file(dict(row))
    except Exception:
        return ''


def _round_attachments(rid):
    try:
        con = _ro(DEPT_DB)
        rows = _rows(con.execute(
            'SELECT a.*, e.round_id AS round_id, rd.campaign_id AS campaign_id '
            'FROM qt_exec_attachments a '
            'JOIN qt_executions e ON e.id=a.exec_id '
            'JOIN qt_rounds rd ON rd.id=e.round_id '
            'WHERE e.round_id=? ORDER BY a.id', (rid,)))
        con.close()
        return rows
    except Exception:
        return []


def _version_package(report):
    p = report.get('package') or {}
    if not p:
        return '', ''
    try:
        cid = p.get('campaign_id')
        rid = p.get('round_id')
        path = _dept_file(p.get('stored_name') or '', cid, rid)
        return path, 'dept_testing:artifact:%s' % p.get('id')
    except Exception:
        return '', ''


def _external_link(version_row):
    try:
        cid = None
        rid = None
        con = _ro(DEPT_DB)
        rows = _rows(con.execute('SELECT * FROM dt_batches WHERE product_code=? AND version_no=? ORDER BY id DESC',
                                 (version_row.get('product_code') or '', version_row.get('version_no') or '')))
        con.close()
        for b in rows:
            if '#' not in (b.get('batch_no') or ''):
                cid, rid = b.get('campaign_id'), b.get('round_id')
                break
        if not cid:
            return ''
        con = _ro(DEPT_DB)
        bundle = _rows(con.execute('SELECT * FROM qt_transfer_bundles WHERE campaign_id=? AND (round_id=? OR 0=?) ORDER BY id DESC LIMIT 1',
                                   (cid, rid, 0)))
        con.close()
        return (bundle[0].get('external_link') or '') if bundle else ''
    except Exception:
        return ''


def _bundle_key(product, version, phase, anchor):
    return '%s|%s|%s|%s' % (product or '', version or '', phase or '', anchor or '')


def _get_bundle(con, key):
    row = con.execute('SELECT * FROM fc_bundles WHERE bundle_key=?', (key,)).fetchone()
    return dict(row) if row else None


def _insert_bundle(con, key, no, product, version, phase, v, release):
    cur = con.execute('''INSERT INTO fc_bundles(bundle_key,bundle_no,product_code,version_no,phase,status,
        review_status,review_submitted_by,review_submitted_at,review_note,released_at,created_at,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                      (key, no, product, version, phase, 'building', v.get('release_review_status') or '',
                       v.get('release_review_submitted_by') or '', v.get('release_review_submitted_at') or '',
                       v.get('release_review_note') or '', v.get('released_at') or '', now(), now()))
    return cur.lastrowid


def _save_bundle_item(con, bundle_id, item):
    con.execute('''INSERT INTO fc_bundle_items(bundle_id,file_id,role,rel_path,sha256,size,status,note,created_at)
        VALUES (?,?,?,?,?,?,?,?,?)''',
                (bundle_id, int(item.get('file_id') or 0), item.get('role') or '',
                 item.get('bundle_rel') or os.path.basename(item.get('path') or ''),
                 item.get('sha256') or '', int(item.get('size') or 0), item.get('status') or 'ok',
                 item.get('note') or '', now()))


def _link_generated(con, file_id, bundle_id, bundle_no, product, version, role):
    """给生成资料补一条来源关联：从资料能反查到它属于哪个资料包、哪个版本。"""
    if not file_id:
        return
    page_url = '/file_center/bundles/%s' % bundle_id
    row = con.execute("SELECT id FROM fc_links WHERE file_id=? AND plugin='file_center' AND entity_id=?",
                      (file_id, str(bundle_id))).fetchone()
    detail = safe_json({'资料包': bundle_no, '角色': role, '产品': product, '版本': version,
                        '来源': '资料中心生成'})
    if row:
        con.execute('''UPDATE fc_links SET entity_type=?,business_no=?,product_code=?,version_no=?,page_url=?,
            confidence='generated',detail_json=? WHERE id=?''',
                    ('发布资料包', bundle_no, product, version, page_url, detail, row['id']))
        return
    con.execute('''INSERT INTO fc_links(file_id,plugin,entity_type,entity_id,business_no,product_code,
        version_no,relation,page_url,confidence,detail_json,created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                (file_id, 'file_center', '发布资料包', str(bundle_id), bundle_no, product, version,
                 '来源', page_url, 'generated', detail, now()))


def _index_generated(con, bundle_id, item, name, category, source_url, product='', version='', bundle_no=''):
    """把生成文件登记到 fc_files，便于资料中心统一检索。

    生成资料同样要写清归属（产品 / 版本 / 资料包编号），否则按版本筛选资料时
    这批最关键的文件会被漏掉（v17.9.35.0 修复）。
    """
    path = item.get('path') or ''
    if not path:
        return 0
    key = 'bundle:%s:%s:%s' % (bundle_id, item.get('role') or '', os.path.basename(path))
    ctx = safe_json({'来源': '资料中心生成', '角色': item.get('role') or '',
                     '资料包': bundle_no, '产品': product, '版本': version})
    row = con.execute('SELECT id FROM fc_files WHERE source_key=?', (key,)).fetchone()
    if row:
        con.execute('''UPDATE fc_files SET title=?,category=?,stored_path=?,source_url=?,size=?,sha256=?,
            business_no=?,product_code=?,version_no=?,context_json=?,
            status='active',last_seen=?,updated_at=? WHERE id=?''',
                    (name, category, path, source_url, item.get('size') or 0, item.get('sha256') or '',
                     bundle_no, product, version, ctx,
                     now(), now(), row['id']))
        _link_generated(con, row['id'], bundle_id, bundle_no, product, version, item.get('role') or '')
        return row['id']
    cur = con.execute('''INSERT INTO fc_files(source_key,sha256,size,ext,original_name,stored_path,source_plugin,
        source_type,source_id,source_url,page_url,category,title,business_no,product_code,version_no,owner,
        participants,uploader,source_time,first_seen,last_seen,status,context_json,note,created_at,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                      (key, item.get('sha256') or '', int(item.get('size') or 0),
                       os.path.splitext(path)[1].lower(), os.path.basename(path), path, 'file_center',
                       '生成资料', str(bundle_id), source_url, '/file_center/bundles/%s' % bundle_id,
                       category, name, bundle_no, product, version,
                       '', '', 'system', now(), now(), now(), 'active', ctx,
                       '资料中心自动生成', now(), now()))
    fid = cur.lastrowid
    _link_generated(con, fid, bundle_id, bundle_no, product, version, item.get('role') or '')
    return fid


def backfill_generated_meta():
    """历史数据回填：老库里生成资料的产品 / 版本 / 资料包编号是空的，按资料包补上。

    只补空值、不覆盖人工改过的值；可重复执行（启动时跑一次，表为空时几乎零成本）。
    """
    ensure_schema()
    con = sqlite3.connect(abspath('data/file_center.db'), timeout=20)
    con.row_factory = sqlite3.Row
    fixed_files = 0
    fixed_links = 0
    try:
        rows = con.execute('''SELECT f.*, b.bundle_no AS b_no, b.product_code AS b_product,
            b.version_no AS b_version FROM fc_files f JOIN fc_bundles b
            ON CAST(f.source_id AS INTEGER)=b.id
            WHERE f.source_plugin='file_center' AND COALESCE(f.source_type,'')='生成资料'
            AND (COALESCE(f.product_code,'')='' OR COALESCE(f.business_no,'')='')''').fetchall()
        for row in rows:
            con.execute('''UPDATE fc_files SET product_code=?,version_no=?,business_no=?,context_json=?,updated_at=?
                WHERE id=?''',
                        (row['b_product'] or '', row['b_version'] or '', row['b_no'] or '',
                         safe_json({'来源': '资料中心生成', '角色': json_load(row['context_json'], {}).get('角色', ''),
                                    '资料包': row['b_no'] or '', '产品': row['b_product'] or '',
                                    '版本': row['b_version'] or ''}), now(), row['id']))
            fixed_files += 1
            before = con.execute("SELECT id FROM fc_links WHERE file_id=? AND plugin='file_center'",
                                 (row['id'],)).fetchone()
            _link_generated(con, row['id'], row['source_id'], row['b_no'] or '',
                            row['b_product'] or '', row['b_version'] or '',
                            json_load(row['context_json'], {}).get('角色', ''))
            if not before:
                fixed_links += 1
        con.commit()
    finally:
        con.close()
    if fixed_files:
        event(event_type='backfill_meta', actor='system',
              detail={'file': fixed_files, 'link': fixed_links})
    return {'file': fixed_files, 'link': fixed_links}


def ensure_bundle(product, version, phase='review', actor='system', force=False):
    with _BUNDLE_LOCK:
        return _ensure_bundle(product, version, phase, actor, force)


def _ensure_bundle(product, version, phase='review', actor='system', force=False):
    ensure_schema()
    bid = 0
    con = sqlite3.connect(abspath('data/file_center.db'), timeout=20)
    con.row_factory = sqlite3.Row
    try:
        vcon = _ro(VERSION_DB)
        v = dict(vcon.execute('SELECT * FROM version_plan_versions WHERE product_code=? AND version_no=?',
                              (product, version)).fetchone() or {})
        release = dict(vcon.execute('SELECT * FROM version_plan_releases WHERE product_code=? AND version_no=?',
                                    (product, version)).fetchone() or {})
        vcon.close()
        if not v:
            raise ValueError('版本不存在：%s %s' % (product, version))
        if phase == 'final':
            if v.get('release_review_status') != '已通过' and v.get('status') != '已发布':
                raise ValueError('该版本尚未通过发布评审，不能生成发布终稿')
        anchor = (v.get('release_review_submitted_at') or v.get('updated_at') or '') if phase == 'review' else (v.get('released_at') or v.get('updated_at') or '')
        key = _bundle_key(product, version, phase, anchor)
        existing = _get_bundle(con, key)
        if existing and not force and existing.get('status') not in ('failed', 'stale'):
            return existing
        # 重建一个已经成功生成的资料包时换新 key，避免 UNIQUE 冲突；
        # 旧包保留为历史（评审稿会在下面标 stale，终稿保持 frozen）。
        # 例外：已冻结终稿“资料不完整”的显式修复，复用同一编号原地补齐，
        # 避免同一版本出现两个 frozen 终稿，用户不知道以哪个为准。
        repair_final = bool(existing and force and phase == 'final'
                            and existing.get('status') == 'frozen'
                            and json_load(existing.get('missing_json'), []))
        if existing and force and existing.get('status') not in ('failed', 'stale') and not repair_final:
            key = key + '|regen:' + secrets.token_hex(4)
            existing = None
        if repair_final:
            no = existing['bundle_no']
        # 评审重提：旧评审稿标 stale，不删除历史
        if phase == 'review':
            con.execute("UPDATE fc_bundles SET status='stale',updated_at=? WHERE product_code=? AND version_no=? "
                        "AND phase='review' AND status IN ('review','incomplete') AND bundle_key<>?",
                        (now(), product, version, key))
        if phase == 'final':
            old_final = con.execute("SELECT id FROM fc_bundles WHERE product_code=? AND version_no=? AND phase='final' "
                                   "AND status='frozen' LIMIT 1", (product, version)).fetchone()
            if old_final and not force:
                return dict(con.execute('SELECT * FROM fc_bundles WHERE id=?', (old_final['id'],)).fetchone())
        if not repair_final:
            no = 'FC-%s-%s-%s-%s' % (_clean(product, 24), _clean(version, 24), phase,
                                    datetime.now().strftime('%Y%m%d%H%M%S') + secrets.token_hex(2))
        if repair_final:
            bid = existing['id']
            con.execute('DELETE FROM fc_bundle_items WHERE bundle_id=?', (bid,))
            con.execute('''UPDATE fc_bundles SET status='building',missing_json='[]',sha256='',size=0,
                error='',review_status=?,review_submitted_by=?,review_submitted_at=?,review_note=?,
                released_at=?,updated_at=? WHERE id=?''',
                        (v.get('release_review_status') or '', v.get('release_review_submitted_by') or '',
                         v.get('release_review_submitted_at') or '', v.get('release_review_note') or '',
                         v.get('released_at') or '', now(), bid))
        elif existing and existing.get('status') in ('failed', 'stale'):
            bid = existing['id']
            # 复用一个失败/失效资料包时先清空旧明细，避免重复条目。
            con.execute('DELETE FROM fc_bundle_items WHERE bundle_id=?', (bid,))
            con.execute('''UPDATE fc_bundles SET bundle_no=?,status='building',review_status=?,
                review_submitted_by=?,review_submitted_at=?,review_note=?,released_at=?,error='',
                created_at=?,updated_at=? WHERE id=?''',
                        (no, v.get('release_review_status') or '', v.get('release_review_submitted_by') or '',
                         v.get('release_review_submitted_at') or '', v.get('release_review_note') or '',
                         v.get('released_at') or '', existing.get('created_at') or now(), now(), bid))
        else:
            bid = _insert_bundle(con, key, no, product, version, phase, v, release)
        con.commit()
    finally:
        con.close()

    try:
        report = build_data(product, version, phase)
        out_dir = os.path.join(release_root(), _clean(product, 40), _clean(version, 40), no)
        if repair_final and os.path.isdir(out_dir):
            # 原地补齐时先清掉旧的包内文件，避免历史版本号文件残留成 _2/_3 重复件。
            shutil.rmtree(out_dir)
        os.makedirs(out_dir, exist_ok=True)
        prev_dirs = _previous_bundle_dirs(product, version, no)
        items, missing = [], list(report.get('missing') or [])

        # 00 说明
        readme = os.path.join(out_dir, '00_README.txt')
        _write_text(readme, (
            '发布资料包 %s\n'
            '产品/版本：%s %s\n'
            '阶段：%s\n'
            '生成时间：%s\n\n'
            '目录说明：\n'
            '  01_版本说明/       版本说明 HTML + Word\n'
            '  02_版本测试报告/   版本测试报告 HTML + Word\n'
            '  03_版本文件/       本次发布/评审使用的版本包\n'
            '  04_测试证据/       部门测试原始报告、测试产物、执行附件\n'
            '  05_闭环清单/       需求闭环与缺陷闭环 CSV\n'
            '  06_评审记录/       发布评审检查项与签核记录\n'
            '  07_履历/           版本履历与需求履历单页（发布时冻结）\n'
            '  08_方案与测试方案/ 每条需求的实现方案与测试方案单页\n\n'
            '说明：版本测试报告是版本级汇总，不替代部门测试原始报告；缺失项已在 MANIFEST.json 标记。\n'
        ) % (no, product, version, '评审稿' if phase == 'review' else '发布终稿', now()))
        _add_item(items, readme, '说明', '00_README.txt', 'ok', '')

        # 01 版本说明
        notes_html_path = os.path.join(out_dir, '01_版本说明', '版本说明.html')
        _write_text(notes_html_path, _notes_html(report))
        _add_item(items, notes_html_path, '版本说明HTML', '01_版本说明/版本说明.html', 'ok', '')
        notes_docx_path = os.path.join(out_dir, '01_版本说明', '版本说明.docx')
        _write_bytes(notes_docx_path, _notes_docx(report))
        _add_item(items, notes_docx_path, '版本说明Word', '01_版本说明/版本说明.docx', 'ok', '')

        # 02 版本测试报告
        html_path = os.path.join(out_dir, '02_版本测试报告', '版本测试报告.html')
        _write_text(html_path, render_html(report))
        _add_item(items, html_path, '版本测试报告HTML', '02_版本测试报告/版本测试报告.html', 'ok', '')
        docx_path = os.path.join(out_dir, '02_版本测试报告', '版本测试报告.docx')
        _write_bytes(docx_path, build_docx(report))
        _add_item(items, docx_path, '版本测试报告Word', '02_版本测试报告/版本测试报告.docx', 'ok', '')

        # 03 版本文件
        pkg_path, pkg_key = _version_package(report)
        pkg_stored = (report.get('package') or {}).get('stored_name') or ''
        if not (pkg_path and os.path.isfile(abspath(pkg_path))):
            # 原上传目录可能因换机/恢复只带库未带文件；评审稿已经归档过同一版本包。
            pkg_prev = _previous_file(prev_dirs, '03_版本文件', [pkg_stored, os.path.basename(pkg_path or '')])
            if pkg_prev:
                pkg_path = pkg_prev
        if pkg_path and os.path.isfile(abspath(pkg_path)):
            _copy(abspath(pkg_path), os.path.join(out_dir, '03_版本文件'),
                  os.path.basename(pkg_path), '版本文件', items, missing,
                  source_url='/dept_testing/artifacts/%s/download' % (report.get('package') or {}).get('id'),
                  file_id=0, note='被测版本包', required=True)
        else:
            ext = _external_link(v)
            if ext:
                p = os.path.join(out_dir, '03_版本文件', '版本文件外链.txt')
                _write_text(p, '版本文件为外链，未随包归档：\n%s\n' % ext)
                _add_item(items, p, '版本文件外链', '03_版本文件/版本文件外链.txt', 'ok', '外链')
                missing.append('版本文件为外链，未随包归档')
            else:
                missing.append('未找到版本文件（发布版本包）')

        # 04 测试证据：原始报告（report dict 不直接带 round_id，从批次补）
        rid = 0
        try:
            con = _ro(DEPT_DB)
            batch = con.execute('SELECT round_id FROM dt_batches WHERE product_code=? AND version_no=? AND batch_no NOT LIKE "%#%" ORDER BY id DESC LIMIT 1',
                                (product, version)).fetchone()
            rid = batch['round_id'] if batch else 0
            con.close()
        except Exception:
            pass
        try:
            con = _ro(DEPT_DB)
            reports = _rows(con.execute('SELECT * FROM qt_reports WHERE round_id=? ORDER BY id', (rid,)))
            con.close()
        except Exception:
            reports = []
        for r in reports:
            p = _dept_report_path(r.get('id'))
            rname = r.get('title') or os.path.basename(p) or ('报告%s.html' % r.get('id'))
            ext = os.path.splitext(p)[1] or '.html'
            if not rname.lower().endswith(ext.lower()):
                rname += ext
            if not (p and os.path.isfile(abspath(p))):
                stored = (r.get('url') or '').split('local:', 1)[-1]
                p = _previous_file(prev_dirs, '04_测试证据/测试报告', [rname, stored]) or p
            _copy(abspath(p), os.path.join(out_dir, '04_测试证据', '测试报告'), rname,
                  '测试报告', items, missing, source_url='/dept_testing/reports/%s/file' % r.get('id'),
                  note='部门测试原始报告', required=False)
        # 测试产物（版本包已放 03 的跳过）
        for a in (report.get('test') or {}).get('artifacts', []) if isinstance(report.get('test'), dict) else []:
            if (report.get('package') or {}).get('id') == a.get('id'):
                continue
            p = _dept_file(a.get('stored_name') or '', a.get('campaign_id'), a.get('round_id'))
            if not (p and os.path.isfile(abspath(p))):
                p = _previous_file(prev_dirs, '04_测试证据/测试产物',
                                   [a.get('file_name') or '', a.get('stored_name') or ''])
            _copy(abspath(p), os.path.join(out_dir, '04_测试证据', '测试产物'),
                  a.get('file_name') or a.get('stored_name') or ('artifact-%s' % a.get('id')),
                  '测试产物', items, missing, source_url='/dept_testing/artifacts/%s/download' % a.get('id'),
                  note=a.get('category') or '测试产物', required=False)
        # 执行附件（同名附件在历史包里以 _2、_3 区分，按出现次序回取）
        seen_att = {}
        for a in _round_attachments(rid):
            p = _dept_exec_file(a.get('stored_name') or '', a.get('round_id'), a.get('exec_id'))
            aname = a.get('file_name') or a.get('stored_name') or ('attachment-%s' % a.get('id'))
            if not (p and os.path.isfile(abspath(p))):
                occ = seen_att.get(aname, 0)
                p = _previous_file(prev_dirs, '04_测试证据/执行附件',
                                   [aname, a.get('original_name') or ''], occurrence=occ)
            seen_att[aname] = seen_att.get(aname, 0) + 1
            _copy(abspath(p), os.path.join(out_dir, '04_测试证据', '执行附件'),
                  aname,
                  '执行附件', items, missing, source_url='/dept_testing/attachments/%s' % a.get('id'),
                  note='部门测试执行附件', required=False)

        # 04 证据索引（即使没有原始证据也保留可读说明）
        ev_lines = ['部门测试原始证据清单（资料中心自动索引）', '']
        if report.get('evidence'):
            for ev in report['evidence']:
                ev_lines.append('%s\t%s\t%s\t%s' % (
                    ev.get('kind') or '证据', ev.get('name') or '',
                    ev.get('uploaded_at') or '', ev.get('sha256') or ''))
        else:
            ev_lines.append('无')
        evpath = os.path.join(out_dir, '04_测试证据', '00_证据索引.txt')
        _write_text(evpath, '\n'.join(ev_lines))
        _add_item(items, evpath, '证据索引', '04_测试证据/00_证据索引.txt', 'ok', '')

        # 05 闭环清单
        dpath = os.path.join(out_dir, '05_闭环清单', '需求闭环.csv')
        _csv(dpath, ['需求单号', '标题', '状态', '负责人', '优先级', '版本', '是否关闭'],
             [[d.get('no') or '', d.get('title') or '', d.get('status') or '', d.get('owner') or '',
               d.get('priority') or '', d.get('version_no') or '', '是' if any(x in (d.get('status') or '') for x in ('已关闭', '已完成', '已验收', '已验证')) else '否']
              for d in report['demands']])
        _add_item(items, dpath, '需求闭环', '05_闭环清单/需求闭环.csv', 'ok', '')
        xpath = os.path.join(out_dir, '05_闭环清单', '缺陷闭环.csv')
        _csv(xpath, ['缺陷号', '描述', '状态', '严重度', '优先级', '处理人', '是否关闭'],
             [[d.get('bug_no') or '', d.get('description') or '', d.get('status') or '', d.get('severity') or '',
               d.get('priority') or '', d.get('assignee') or '',
               '是' if ('关闭' in (d.get('status') or '') or '已验证' in (d.get('status') or '')) else '否']
              for d in report['defects']])
        _add_item(items, xpath, '缺陷闭环', '05_闭环清单/缺陷闭环.csv', 'ok', '')
        wpath = os.path.join(out_dir, '05_闭环清单', 'WBS交付任务.csv')
        _csv(wpath, ['WBS编号', '任务', '状态', '负责人', '参与人', '计划开始', '计划结束', '实际开始', '实际结束', '关闭判定'],
             [[w.get('wbs_code') or ('WBS-%s' % w.get('id')), w.get('name') or '', w.get('status') or '',
               w.get('owner') or '', w.get('participants') or '', w.get('plan_start') or '',
               w.get('plan_end') or '', w.get('actual_start') or '', w.get('actual_end') or '',
               w.get('closure') or ''] for w in report.get('wbs') or []])
        _add_item(items, wpath, 'WBS交付任务', '05_闭环清单/WBS交付任务.csv', 'ok', '')
        _write_text(os.path.join(out_dir, '05_闭环清单', '完整性说明.txt'),
                    '\n'.join(report.get('missing') or ['资料完整。']))
        _add_item(items, os.path.join(out_dir, '05_闭环清单', '完整性说明.txt'),
                  '完整性说明', '05_闭环清单/完整性说明.txt', 'ok', '')

        # 06 评审记录
        cpath = os.path.join(out_dir, '06_评审记录', '检查项.csv')
        _csv(cpath, ['检查项', '结果', '证据', '检查人', '检查时间'],
             [[c.get('label') or '', c.get('result') or '', c.get('evidence') or '',
               c.get('checked_by') or '', c.get('checked_at') or ''] for c in report['checks']])
        _add_item(items, cpath, '评审检查项', '06_评审记录/检查项.csv', 'ok', '')
        spath = os.path.join(out_dir, '06_评审记录', '签核记录.csv')
        _csv(spath, ['角色', '评审人', '结论', '意见', '时间'],
             [[s.get('role') or '', s.get('reviewer') or '', s.get('verdict') or '',
               s.get('comment') or '', s.get('signed_at') or ''] for s in report['signoffs']])
        _add_item(items, spath, '评审签核', '06_评审记录/签核记录.csv', 'ok', '')

        # 07/08：发布终稿才生成；履历先冻结，再把单页放进包内。
        if phase == 'final':
            try:
                from . import trace as trace_mod
                demand_rows = report.get('demands') or []
                planned = len(items) + 1 + len(demand_rows) * 3
                infos = trace_mod.freeze_version_bundle(
                    product, version, actor=actor, source='release',
                    archive={'bundle_no': no, 'count': planned,
                             'status': '完整' if not missing else '待核',
                             'frozen_at': now(), 'generated_at': now(), 'created_by': actor},
                    demand_nos=[d.get('no') for d in demand_rows if d.get('no')])
                ledger_dir = os.path.join(out_dir, '07_履历')
                for info in infos:
                    src = abspath(info.get('html_path') or '')
                    if not src or not os.path.isfile(src):
                        continue
                    if info.get('demand_no'):
                        name = '%s_需求履历.html' % _clean(info['demand_no'], 40)
                        role = '需求履历'
                    else:
                        name = '版本履历_%s.html' % _clean(version, 40)
                        role = '版本履历'
                    item = _copy(src, ledger_dir, name, role, items, missing, required=True)
                    if item.get('status') != 'ok':
                        continue
                    item['bundle_rel'] = '07_履历/' + os.path.basename(item.get('path') or name)
                for d in demand_rows:
                    no = d.get('no') or ''
                    if not no:
                        continue
                    plan_dir = os.path.join(out_dir, '08_方案与测试方案')
                    scheme_html = trace_mod.render_demand_doc(no, 'scheme')
                    test_html = trace_mod.render_demand_doc(no, 'test_plan')
                    sname = '%s_实现方案.html' % _clean(no, 40)
                    tname = '%s_测试方案.html' % _clean(no, 40)
                    _write_text(os.path.join(plan_dir, sname), scheme_html)
                    _write_text(os.path.join(plan_dir, tname), test_html)
                    _add_item(items, os.path.join(plan_dir, sname), '需求实现方案',
                              '08_方案与测试方案/' + sname, 'ok', '')
                    _add_item(items, os.path.join(plan_dir, tname), '需求测试方案',
                              '08_方案与测试方案/' + tname, 'ok', '')
            except Exception as e:
                missing.append('履历/方案归档失败：%s' % e)

        # v17.9.40.0：需求/缺陷里贴的图一并进包，按记录分目录，缺图写进 missing
        try:
            missing.extend(_collect_paste_images(v.get('version_no') or version,
                                                v.get('product_code') or product, out_dir, items))
        except Exception as e:
            missing.append('图片证据收集失败：%s' % e)

        # MANIFEST：只暴露包内路径，不写平台内部存储路径。
        manifest_items = []
        for it in items:
            m = {k: v for k, v in it.items() if k not in ('path', 'file_id')}
            if it.get('path'):
                m['bundle_rel'] = os.path.relpath(abspath(it['path']), out_dir).replace('\\', '/')
            manifest_items.append(m)
        manifest = {
            'bundle_no': no, 'product_code': product, 'version_no': version, 'phase': phase,
            'status': '评审稿' if phase == 'review' else '发布终稿',
            'review_status': v.get('release_review_status') or '',
            'review_submitted_by': v.get('release_review_submitted_by') or '',
            'review_submitted_at': v.get('release_review_submitted_at') or '',
            'released_at': v.get('released_at') or '',
            'generated_at': now(), 'data_cutoff': now(),
            'missing': missing,
            'items': manifest_items,
        }
        mpath = os.path.join(out_dir, 'MANIFEST.json')
        _write_text(mpath, json.dumps(manifest, ensure_ascii=False, indent=2))
        _add_item(items, mpath, '清单', 'MANIFEST.json', 'ok', '')

        # 压缩包
        zpath = os.path.join(out_dir, '%s.zip' % no)
        with zipfile.ZipFile(zpath, 'w', zipfile.ZIP_DEFLATED) as z:
            for it in items:
                if it.get('path'):
                    p = abspath(it['path'])
                    if os.path.isfile(p):
                        z.write(p, os.path.relpath(p, out_dir).replace('\\', '/'))
        zsha = _sha(zpath)
        zsize = os.path.getsize(zpath)

        # 写库
        con = sqlite3.connect(abspath('data/file_center.db'), timeout=20)
        con.row_factory = sqlite3.Row
        try:
            # 生成文件登记到索引；先拿 file_id，再写资料包明细，页面上才能直接点开。
            roles = {
                '版本测试报告HTML': ('版本测试报告', '/file_center/bundles/%s/report' % bid, 'html'),
                '版本测试报告Word': ('版本测试报告', '/file_center/bundles/%s/report.docx' % bid, 'docx'),
                '版本说明HTML': ('版本说明', '/file_center/bundles/%s/notes' % bid, 'html'),
                '版本说明Word': ('版本说明', '/file_center/bundles/%s/notes.docx' % bid, 'docx'),
                '版本文件': ('版本文件', '', 'file'),
                '发布资料包': ('发布资料包', '/file_center/bundles/%s/download' % bid, 'zip'),
            }
            for it in items:
                cat, surl, _ = roles.get(it.get('role'), ('发布资料', '', ''))
                if it.get('role') in ('版本测试报告HTML', '版本测试报告Word', '版本说明HTML', '版本说明Word'):
                    it['file_id'] = _index_generated(con, bid, it, os.path.basename(it['path']), cat, surl,
                                                     v.get('product_code') or product,
                                                     v.get('version_no') or version, no)
            for it in items:
                if it.get('path'):
                    it['bundle_rel'] = os.path.relpath(abspath(it['path']), out_dir).replace('\\', '/')
                _save_bundle_item(con, bid, it)
            zip_item = {'role': '发布资料包', 'path': rel(zpath), 'sha256': zsha, 'size': zsize,
                        'bundle_rel': os.path.basename(zpath),
                        'status': 'ok', 'source_url': '/file_center/bundles/%s/download' % bid,
                        'file_id': 0, 'note': '发布资料包 ZIP', 'name': os.path.basename(zpath)}
            zip_item['file_id'] = _index_generated(con, bid, zip_item, os.path.basename(zpath), '发布资料包',
                                                    '/file_center/bundles/%s/download' % bid,
                                                    v.get('product_code') or product,
                                                    v.get('version_no') or version, no)
            _save_bundle_item(con, bid, zip_item)
            status = 'review' if phase == 'review' else 'frozen'
            con.execute('''UPDATE fc_bundles SET status=?,zip_path=?,manifest_path=?,report_html_path=?,
                report_docx_path=?,notes_html_path=?,notes_docx_path=?,sha256=?,size=?,missing_json=?,
                generated_at=?,frozen_at=?,updated_at=? WHERE id=?''',
                        (status, rel(zpath), rel(mpath), rel(html_path), rel(docx_path), rel(notes_html_path),
                         rel(notes_docx_path), zsha, zsize, safe_json(missing), now(),
                         now() if phase == 'final' else '', now(), bid))
            con.commit()
            row = dict(con.execute('SELECT * FROM fc_bundles WHERE id=?', (bid,)).fetchone())
        finally:
            con.close()
        event(bundle_id=bid, event_type='bundle_created' if phase == 'review' else 'bundle_frozen',
              actor=actor, detail={'bundle_no': no, 'missing': len(missing)})
        if phase == 'final':
            # 终稿冻结顺手核验一次：这样别人打开履历就能看到“引用证据还在不在”，
            # 不用等谁记得去点「立即核验」（v17.9.35.0）。
            try:
                from . import integrity as integrity_mod
                # 核验这个版本引用的全部证据：两个阶段的资料包、包内文件、履历快照，
                # 这样履历页头部能直接给“13/13 通过”，而不是只核终稿包自己。
                prod, ver = v.get('product_code') or product, v.get('version_no') or version
                con2 = sqlite3.connect(abspath('data/file_center.db'), timeout=20)
                con2.row_factory = sqlite3.Row
                try:
                    b_ids = [r['id'] for r in con2.execute(
                        'SELECT id FROM fc_bundles WHERE product_code=? AND version_no=?', (prod, ver))]
                    f_ids = [r['file_id'] for r in con2.execute(
                        'SELECT i.file_id FROM fc_bundle_items i JOIN fc_bundles b ON b.id=i.bundle_id '
                        'WHERE b.product_code=? AND b.version_no=?', (prod, ver))]
                    t_ids = [r['id'] for r in con2.execute(
                        "SELECT id FROM fc_traces WHERE kind='version' AND product_code=? AND version_no=?",
                        (prod, ver))]
                finally:
                    con2.close()
                integrity_mod.run_integrity(actor=actor, file_ids=[x for x in f_ids if x],
                                            bundle_ids=b_ids, trace_ids=t_ids)
            except Exception:
                pass
        return row
    except Exception as e:
        if bid:
            con = sqlite3.connect(abspath('data/file_center.db'), timeout=20)
            try:
                con.execute("UPDATE fc_bundles SET status='failed',error=?,updated_at=? WHERE id=?", (str(e), now(), bid))
                con.commit()
            finally:
                con.close()
        raise



def _collect_paste_images(version_no, product, out_dir, items):
    """v17.9.40.0：把本版本需求/缺陷里贴的图收进资料包「图片证据」。

    图片本体在 data/paste_uploads/，平台库 business.db 的 paste_links 记着
    「哪条记录哪个字段的第几张图」，这里按版本把相关记录找出来，按记录分目录拷贝。
    返回缺失提示列表（图被清理或记录缺号时写进 MANIFEST.missing，不静默丢）。
    """
    missing = []
    try:
        con = sqlite3.connect(abspath('business.db'), timeout=20)
        con.row_factory = sqlite3.Row
    except Exception as e:
        return ['图片证据库打不开：%s' % e]
    try:
        targets = []   # (ref_type, ref_id, 目录名)
        # 缺陷：发现版本命中，或挂在目标版本等于本版本的测试任务下
        try:
            dcon = sqlite3.connect(abspath(DEPT_DB), timeout=20)
            dcon.row_factory = sqlite3.Row
            try:
                seen = set()
                for r in dcon.execute(
                        'SELECT d.id AS id, d.bug_no AS bug_no FROM qt_defects d '
                        'LEFT JOIN qt_campaigns c ON c.id=d.campaign_id '
                        'WHERE (COALESCE(d.found_version,\'\')=? ) OR (COALESCE(c.target_version,\'\')=?)',
                        (version_no, version_no)):
                    if r['id'] in seen:
                        continue
                    seen.add(r['id'])
                    targets.append(('defect', r['id'], '缺陷_%s' % _clean(r['bug_no'] or ('BUG-%s' % r['id']))))
            finally:
                dcon.close()
        except Exception as e:
            missing.append('缺陷贴图定位失败：%s' % e)
        # 需求：版本号命中
        try:
            ocon = sqlite3.connect(abspath('data/demand_order.db'), timeout=20)
            ocon.row_factory = sqlite3.Row
            try:
                for r in ocon.execute(
                        'SELECT id, COALESCE(no,\'\') AS code FROM demand_order_orders '
                        'WHERE COALESCE(version_no,\'\')=?', (version_no,)):
                    targets.append(('demand', r['id'], '需求_%s' % _clean(r['code'] or ('#%s' % r['id']))))
            finally:
                ocon.close()
        except Exception as e:
            missing.append('需求贴图定位失败：%s' % e)

        src_root = rel('data/paste_uploads')
        total = 0
        for ref_type, ref_id, folder in targets:
            rows = con.execute(
                'SELECT l.field AS field, l.seq AS seq, i.stored AS stored FROM paste_links l '
                'JOIN paste_images i ON i.token=l.token '
                'WHERE l.ref_type=? AND l.ref_id=? ORDER BY l.field, l.seq, l.id',
                (ref_type, ref_id)).fetchall()
            for r in rows:
                src = os.path.join(src_root, r['stored'] or '')
                if not r['stored'] or not os.path.isfile(src):
                    missing.append('%s 的%s第%s张图文件缺失' % (folder, r['field'], r['seq'] or ''))
                    continue
                ext = os.path.splitext(src)[1].lower() or '.png'
                dst_rel = '图片证据/%s/%s_图%s%s' % (folder, _clean(r['field'] or '图'), r['seq'] or '', ext)
                dst = os.path.join(out_dir, dst_rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    shutil.copy2(src, dst)
                except Exception as e:
                    missing.append('%s 复制失败：%s' % (dst_rel, e))
                    continue
                _add_item(items, dst, '图片证据', dst_rel, 'ok', '文本框贴图')
                total += 1
        if not total:
            return missing + []
        return missing
    finally:
        con.close()

def _add_item(items, path, role, rel_path, status='ok', note=''):
    if not path or not os.path.isfile(path):
        return
    items.append({'role': role, 'path': rel(path), 'sha256': _sha(path), 'size': os.path.getsize(path),
                  'bundle_rel': rel_path, 'status': status, 'source_url': '', 'file_id': 0, 'note': note,
                  'name': os.path.basename(path)})


# --------------------------------------------------------------------------
# 版本列表
# --------------------------------------------------------------------------
def version_list():
    if not os.path.isfile(rel(VERSION_DB)):
        return []
    products = {}
    try:
        con = _ro(VERSION_DB)
        product_rows = _rows(con.execute('SELECT * FROM version_plan_products'))
        products = {r['code']: r['name'] for r in product_rows}
        owners = {r['code']: r.get('owner') or '' for r in product_rows}
        versions = _rows(con.execute('SELECT * FROM version_plan_versions ORDER BY id DESC'))
        con.close()
    except Exception:
        return []
    con = sqlite3.connect(abspath('data/file_center.db'))
    con.row_factory = sqlite3.Row
    try:
        bundles = _rows(con.execute('SELECT * FROM fc_bundles ORDER BY id DESC'))
        con.close()
    finally:
        try:
            con.close()
        except Exception:
            pass
    byver = {}
    for b in bundles:
        k = (b.get('product_code'), b.get('version_no'))
        byver.setdefault(k, []).append(b)
    out = []
    for v in versions:
        k = (v.get('product_code'), v.get('version_no'))
        bs = byver.get(k, [])
        final = next((b for b in bs if b.get('phase') == 'final' and b.get('status') == 'frozen'), None)
        review = next((b for b in bs if b.get('phase') == 'review' and b.get('status') in ('review', 'incomplete')), None)
        out.append({**v, 'product_name': products.get(v.get('product_code'), v.get('product_code')),
                    'product_owner': owners.get(v.get('product_code'), ''),
                    'final_bundle': final, 'review_bundle': review,
                    'bundle_count': len([b for b in bs if b.get('status') != 'stale'])})
    return out


def bundle_item_counts(ids):
    """批量取资料包入包文件数：版本列表一次查完，避免每行两条 COUNT。"""
    ids = sorted({int(x) for x in (ids or []) if x})
    if not ids:
        return {}
    con = sqlite3.connect(abspath('data/file_center.db'))
    try:
        marks = ','.join('?' * len(ids))
        rows = con.execute('SELECT bundle_id, COUNT(*) FROM fc_bundle_items WHERE bundle_id IN (%s) '
                           'GROUP BY bundle_id' % marks, tuple(ids)).fetchall()
        return {int(r[0]): int(r[1] or 0) for r in rows}
    except Exception:
        return {}
    finally:
        try:
            con.close()
        except Exception:
            pass


def bundle_item_count(bundle_id):
    """资料包内实际入包的文件数；缺失项不在 fc_bundle_items 里。"""
    if not bundle_id:
        return 0
    con = sqlite3.connect(abspath('data/file_center.db'))
    try:
        row = con.execute('SELECT COUNT(*) FROM fc_bundle_items WHERE bundle_id=?', (bundle_id,)).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0
    finally:
        con.close()


def auto_pending(limit_final=2):
    """后台自动生成：待发布评审的评审稿；近期已发布的终稿（限流，避免启动时全量重跑）。"""
    rows = version_list()
    now_dt = datetime.now()
    made = []
    finals = 0
    for v in rows:
        try:
            if v.get('status') == '待发布评审' and not v.get('review_bundle'):
                made.append(ensure_bundle(v.get('product_code'), v.get('version_no'), 'review', 'auto')['bundle_no'])
            elif v.get('status') == '已发布' and v.get('release_review_status') == '已通过' and not v.get('final_bundle'):
                released = v.get('released_at') or ''
                if released:
                    try:
                        rd = datetime.strptime(released[:10], '%Y-%m-%d')
                        if rd < now_dt - timedelta(days=30):
                            continue
                    except Exception:
                        pass
                if finals < limit_final:
                    made.append(ensure_bundle(v.get('product_code'), v.get('version_no'), 'final', 'auto')['bundle_no'])
                    finals += 1
        except Exception:
            continue
    return made


def _visible_rel(p):
    p = (p or '').replace('\\', '/')
    if 'uploads/releases/' in p:
        tail = p.split('uploads/releases/', 1)[1].split('/')
        if len(tail) > 3:
            return '/'.join(tail[3:])
    return p


def bundle_files(bundle_id):
    con = sqlite3.connect(abspath('data/file_center.db'))
    con.row_factory = sqlite3.Row
    try:
        rows = _rows(con.execute('SELECT * FROM fc_bundle_items WHERE bundle_id=? ORDER BY id', (bundle_id,)))
        for r in rows:
            r['rel_path'] = _visible_rel(r.get('rel_path'))
        return rows
    finally:
        con.close()


def get_bundle(bundle_id):
    con = sqlite3.connect(abspath('data/file_center.db'))
    con.row_factory = sqlite3.Row
    try:
        row = con.execute('SELECT * FROM fc_bundles WHERE id=?', (bundle_id,)).fetchone()
        return dict(row) if row else None
    finally:
        con.close()
