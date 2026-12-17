# -*- coding: utf-8 -*-
"""资料中心·完整性核验与审计。

审计口径：
- 文件：路径存在、大小一致、SHA256 与索引一致；
- 资料包：ZIP 存在、大小一致、SHA256 与发布时记录一致；
- 履历快照：HTML 存在且非空（快照哈希是正文摘要，不能直接与 HTML 文件字节比较）。
每次核验结果写入 fc_checks，保留最近一次状态，供审计回溯。
"""
import hashlib
import os

from .db import abspath, connect, event, json_load, now, rel, safe_json


def _sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _insert(con, object_type, object_id, object_key, path, expected_sha, actual_sha,
            expected_size, actual_size, status, detail):
    con.execute('''INSERT INTO fc_checks(object_type,object_id,object_key,path,expected_sha,actual_sha,
        expected_size,actual_size,status,detail,checked_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(object_type,object_id) DO UPDATE SET
        object_key=excluded.object_key,path=excluded.path,expected_sha=excluded.expected_sha,
        actual_sha=excluded.actual_sha,expected_size=excluded.expected_size,actual_size=excluded.actual_size,
        status=excluded.status,detail=excluded.detail,checked_at=excluded.checked_at''',
                (object_type, object_id, object_key, path, expected_sha or '', actual_sha or '',
                 int(expected_size or 0), int(actual_size or 0), status, detail or '', now()))


def _check_file(con, row):
    p = abspath(row.get('stored_path') or '')
    key = row.get('source_key') or row.get('stored_path') or '-'
    if not p or not os.path.isfile(p):
        _insert(con, 'file', row['id'], key, row.get('stored_path') or '', row.get('sha256') or '', '',
                int(row.get('size') or 0), 0, 'missing', '文件不存在或不可读')
        return 'missing'
    size = os.path.getsize(p)
    actual = _sha256(p)
    expected = row.get('sha256') or ''
    if size != int(row.get('size') or 0):
        _insert(con, 'file', row['id'], key, row.get('stored_path'), expected, actual,
                int(row.get('size') or 0), size, 'mismatch', '大小与索引不一致')
        return 'mismatch'
    if expected and actual != expected:
        _insert(con, 'file', row['id'], key, row.get('stored_path'), expected, actual,
                int(row.get('size') or 0), size, 'mismatch', 'SHA256 与索引不一致（文件可能被替换）')
        return 'mismatch'
    _insert(con, 'file', row['id'], key, row.get('stored_path'), expected, actual,
            int(row.get('size') or 0), size, 'ok', '通过')
    return 'ok'


def _check_bundle(con, row):
    p = abspath(row.get('zip_path') or '')
    key = row.get('bundle_no') or row.get('bundle_key') or '-'
    if not p or not os.path.isfile(p):
        _insert(con, 'bundle', row['id'], key, row.get('zip_path') or '', row.get('sha256') or '', '',
                int(row.get('size') or 0), 0, 'missing', '资料包 ZIP 不存在')
        return 'missing'
    size = os.path.getsize(p)
    actual = _sha256(p)
    expected = row.get('sha256') or ''
    if size != int(row.get('size') or 0):
        _insert(con, 'bundle', row['id'], key, row.get('zip_path'), expected, actual,
                int(row.get('size') or 0), size, 'mismatch', 'ZIP 大小与发布记录不一致')
        return 'mismatch'
    if expected and actual != expected:
        _insert(con, 'bundle', row['id'], key, row.get('zip_path'), expected, actual,
                int(row.get('size') or 0), size, 'mismatch', 'ZIP SHA256 与发布记录不一致')
        return 'mismatch'
    _insert(con, 'bundle', row['id'], key, row.get('zip_path'), expected, actual,
            int(row.get('size') or 0), size, 'ok', '通过')
    return 'ok'


def _check_trace(con, row):
    p = abspath(row.get('html_path') or '')
    key = row.get('trace_no') or row.get('trace_key') or '-'
    if not p or not os.path.isfile(p):
        _insert(con, 'trace', row['id'], key, row.get('html_path') or '', row.get('sha256') or '', '',
                0, 0, 'missing', '履历 HTML 不存在')
        return 'missing'
    size = os.path.getsize(p)
    actual = _sha256(p)
    status = 'ok' if size > 0 else 'mismatch'
    _insert(con, 'trace', row['id'], key, row.get('html_path'), row.get('sha256') or '', actual,
            0, size, status, '通过' if status == 'ok' else 'HTML 为空')
    return status


def run_integrity(limit=2000, actor='system'):
    """核验文件、资料包、履历快照；返回统计。

    limit 控制单次最多核验对象数，避免一次请求长时间占用线程。
    统计口径按“本次实际核验”的对象计数。
    """
    con = connect()
    stats = {'file': 0, 'bundle': 0, 'trace': 0, 'ok': 0, 'missing': 0, 'mismatch': 0, 'error': 0}
    try:
        con.execute('''CREATE TABLE IF NOT EXISTS fc_checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            object_type TEXT NOT NULL,
            object_id INTEGER NOT NULL,
            object_key TEXT DEFAULT '',
            path TEXT DEFAULT '',
            expected_sha TEXT DEFAULT '',
            actual_sha TEXT DEFAULT '',
            expected_size INTEGER DEFAULT 0,
            actual_size INTEGER DEFAULT 0,
            status TEXT DEFAULT '',
            detail TEXT DEFAULT '',
            checked_at TEXT DEFAULT '',
            UNIQUE(object_type, object_id)
        )''')
        con.execute('CREATE INDEX IF NOT EXISTS idx_fc_checks_status ON fc_checks(status)')
        con.execute('CREATE INDEX IF NOT EXISTS idx_fc_checks_time ON fc_checks(checked_at)')
        # 只核验非删除、非明显空壳对象
        con.execute("DELETE FROM fc_checks WHERE object_type='file' AND object_id IN (SELECT id FROM fc_files WHERE COALESCE(stored_path,'')='')")
        files = con.execute('SELECT * FROM fc_files WHERE COALESCE(status,\'\')<>\'deleted\' AND COALESCE(stored_path,\'\')<>\'\' ORDER BY id DESC LIMIT ?',
                            (limit,)).fetchall()
        for row in files:
            try:
                st = _check_file(con, dict(row))
            except Exception as e:
                st = 'error'
                _insert(con, 'file', row['id'], row['source_key'] or '', row['stored_path'] or '', '', '', 0, 0,
                        'error', str(e)[:300])
            stats['file'] += 1
            stats[st] = stats.get(st, 0) + 1
        bundles = con.execute('SELECT * FROM fc_bundles ORDER BY id DESC LIMIT ?', (limit,)).fetchall()
        for row in bundles:
            try:
                st = _check_bundle(con, dict(row))
            except Exception as e:
                st = 'error'
                _insert(con, 'bundle', row['id'], row['bundle_no'] or '', row['zip_path'] or '', '', '', 0, 0,
                        'error', str(e)[:300])
            stats['bundle'] += 1
            stats[st] = stats.get(st, 0) + 1
        traces = con.execute('SELECT * FROM fc_traces ORDER BY id DESC LIMIT ?', (limit,)).fetchall()
        for row in traces:
            try:
                st = _check_trace(con, dict(row))
            except Exception as e:
                st = 'error'
                _insert(con, 'trace', row['id'], row['trace_no'] or '', row['html_path'] or '', '', '', 0, 0,
                        'error', str(e)[:300])
            stats['trace'] += 1
            stats[st] = stats.get(st, 0) + 1
        con.commit()
        con.execute('''INSERT INTO fc_scan_state(source,status,detail,scanned_at,updated_at)
            VALUES ('integrity',?,?,?,?)
            ON CONFLICT(source) DO UPDATE SET status=excluded.status,detail=excluded.detail,
            scanned_at=excluded.scanned_at,updated_at=excluded.updated_at''',
                    ('ok' if stats['mismatch'] == 0 and stats['missing'] == 0 and stats['error'] == 0 else 'warn',
                     safe_json(stats), now(), now()))
        con.commit()
    finally:
        con.close()
    event(event_type='integrity_run', actor=actor, detail=stats)
    return stats


def summary():
    con = connect()
    try:
        rows = con.execute('SELECT status, COUNT(*) AS n FROM fc_checks GROUP BY status').fetchall()
        counts = {r['status']: r['n'] for r in rows}
        last = con.execute('SELECT * FROM fc_scan_state WHERE source=\'integrity\'').fetchone()
        failures = [dict(r) for r in con.execute('''SELECT * FROM fc_checks WHERE status IN ('missing','mismatch','error')
            ORDER BY checked_at DESC LIMIT 200''').fetchall()]
        events = [dict(r) for r in con.execute('''SELECT * FROM fc_events ORDER BY id DESC LIMIT 40''').fetchall()]
        return {'counts': counts, 'last': dict(last) if last else None,
                'detail': json_load((last['detail'] if last else '') or '{}', {}),
                'failures': failures, 'events': events}
    finally:
        con.close()
