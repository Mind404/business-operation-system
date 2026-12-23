# -*- coding: utf-8 -*-
"""需求历史迁移小工具（完全独立，不碰平台目录）

用法：
  解压到任意目录，双击“启动迁移工具.bat”，浏览器打开本工具。
  第一次使用时，在页面里填平台根目录，点“导入平台数据快照”；
  工具只读取平台数据库，复制一份到自己的 data 目录，之后所有处理都在副本上。
  工具不会写平台 app/data，只会生成一个可替换的 demand_order.db 压缩包；
  由使用者停平台后手动替换，风险可控、可回退。

只依赖 Python 标准库 + openpyxl + Flask（随包附带 python 运行时）。
"""
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import sys
import threading
import time
import webbrowser
import zipfile
from datetime import date, datetime
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_file

TOOL_DIR = Path(__file__).resolve().parent
DATA_DIR = TOOL_DIR / 'data'
WORK_DIR = TOOL_DIR / 'work'
BACKUP_DIR = TOOL_DIR / 'backups'
OUT_DIR = TOOL_DIR / 'out'
for d in (DATA_DIR, WORK_DIR, BACKUP_DIR, OUT_DIR):
    d.mkdir(parents=True, exist_ok=True)

MAIN_DB = DATA_DIR / 'business.db'
DEMAND_DB = DATA_DIR / 'demand_order.db'
VERSION_DB = DATA_DIR / 'version_plan.db'
UI_FILE = TOOL_DIR / 'ui.html'
SNAPSHOT_META = DATA_DIR / 'snapshot.json'

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 32 * 1024 * 1024

HEADER_ALIASES = {
    'seq': ['序号', '编号'],
    'title': ['需求名称', '需求标题', '标题'],
    'product': ['模组类型', '产品型号', '产品', '模组'],
    'content': ['需求内容', '需求描述', '内容'],
    'expected': ['预计需求时间', '需求时间', '预计时间'],
    'customer': ['需求单位', '客户单位', '需求方'],
    'owner': ['需求跟进人', '跟进人', '负责人'],
    'adopt': ['需求是否采纳', '是否采纳'],
    'version': ['版本响应情况', '版本响应', '响应情况'],
    'closed': ['需求是否闭环', '是否闭环', '闭环'],
    'remark': ['备注', '说明'],
}

TABLE_LOGICAL = {
    'orders': 'demand_order_orders',
    'timeline': 'demand_order_timeline',
}


def snapshot_ready():
    return MAIN_DB.is_file() and DEMAND_DB.is_file() and VERSION_DB.is_file()


def snapshot_info():
    if not snapshot_ready():
        return {'ready': False}
    info = {'ready': True, 'data_dir': str(DATA_DIR)}
    try:
        meta = json.loads(SNAPSHOT_META.read_text(encoding='utf-8'))
        info.update(meta)
    except Exception:
        pass
    try:
        con = sqlite3.connect(str(DEMAND_DB))
        try:
            tables = resolve_tables()
            info['orders'] = con.execute('SELECT COUNT(*) FROM %s' % tables['orders']).fetchone()[0]
        finally:
            con.close()
    except Exception:
        pass
    return info


def sqlite_copy(src, dst):
    """只读打开源库，用 SQLite backup API 复制；不创建/修改源库的 -wal/-shm。"""
    source = sqlite3.connect(src.resolve().as_uri() + '?mode=ro', uri=True, timeout=30)
    target = sqlite3.connect(str(dst))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def import_snapshot(platform_root):
    """只读平台库，复制三份到工具自己的 data 目录；绝不写平台目录。"""
    root = Path(platform_root).expanduser().resolve()
    app_dir = root / 'app'
    data_dir = app_dir / 'data'
    src_main = app_dir / 'business.db'
    src_demand = data_dir / 'demand_order.db'
    src_version = data_dir / 'version_plan.db'
    missing = [str(p) for p in (src_main, src_demand, src_version) if not p.is_file()]
    if missing:
        raise RuntimeError('平台目录不完整，缺少：' + '；'.join(missing))

    # 已有的工作副本先留一份，避免误覆盖
    if snapshot_ready():
        ts = datetime.now().strftime('%Y%m%d_%H%M%S')
        for f in (MAIN_DB, DEMAND_DB, VERSION_DB):
            if f.is_file():
                shutil.copy2(str(f), str(BACKUP_DIR / ('snapshot_%s_%s' % (ts, f.name))))

    sqlite_copy(src_main, MAIN_DB)
    sqlite_copy(src_version, VERSION_DB)
    sqlite_copy(src_demand, DEMAND_DB)
    meta = {
        'source_root': str(root),
        'imported_at': now_text(),
    }
    SNAPSHOT_META.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding='utf-8')
    return {'root': str(root), 'source_root': str(root), 'imported_at': meta['imported_at']}


def now_text():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def clean(value):
    if value is None:
        return ''
    if isinstance(value, datetime):
        return value.strftime('%Y-%m-%d')
    if isinstance(value, date):
        return value.strftime('%Y-%m-%d')
    return str(value).replace('\xa0', ' ').strip()


def compact(value):
    return re.sub(r'[\s\u3000]+', '', clean(value))


def resolve_tables():
    """从主库 plugin_tables 取实际表名；标准部署就是原名。"""
    result = dict(TABLE_LOGICAL)
    try:
        con = sqlite3.connect(str(MAIN_DB))
        try:
            for logical, name in TABLE_LOGICAL.items():
                row = con.execute(
                    'SELECT actual_name FROM plugin_tables WHERE plugin_id=? AND logical_name=?',
                    ('demand_order', name)).fetchone()
                if row and row[0]:
                    result[logical] = row[0]
        finally:
            con.close()
    except Exception:
        pass
    return result


def load_products():
    products = []
    try:
        con = sqlite3.connect(str(VERSION_DB))
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                "SELECT code,name,status FROM version_plan_products "
                "WHERE COALESCE(status,'启用')='启用' ORDER BY code").fetchall()
            products = [{'code': (r['code'] or '').strip(),
                         'name': (r['name'] or '').strip()} for r in rows if (r['code'] or '').strip()]
        finally:
            con.close()
    except Exception:
        pass
    return products


def load_users():
    users = []
    try:
        con = sqlite3.connect(str(MAIN_DB))
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                'SELECT username, display_name FROM users '
                "WHERE is_active=1 AND COALESCE(deleted,0)=0 ORDER BY username").fetchall()
            for r in rows:
                username = (r['username'] or '').strip()
                if username:
                    users.append({'username': username,
                                  'display_name': (r['display_name'] or username).strip()})
        finally:
            con.close()
    except Exception:
        pass
    return users


def header_key(text):
    s = compact(text)
    for key, aliases in HEADER_ALIASES.items():
        for alias in aliases:
            a = compact(alias)
            # 两个字的泛词（如“产品”）只允许精确命中，避免把“需求是否采纳（产品研发）”误判成产品列。
            if s == a or (len(a) >= 3 and a in s):
                return key
    return ''


def find_header(ws, max_scan=30):
    best = (0, None, {})
    for idx, row in enumerate(ws.iter_rows(min_row=1, max_row=min(max_scan, ws.max_row)), start=1):
        mapping = {}
        for col, cell in enumerate(row, start=1):
            key = header_key(cell.value)
            if key and key not in mapping:
                mapping[key] = col
        score = len(mapping)
        if score > best[0]:
            best = (score, idx, mapping)
    if best[0] < 3 or 'title' not in best[2]:
        return None, 0, {}
    return best[2], best[1], {}


def split_products(raw):
    s = clean(raw)
    if not s:
        return []
    s = re.sub(r'[（(][^）)]*[）)]', '', s)
    parts = re.split(r'[、,，/;；+＋\n\r]+', s)
    out = []
    for p in parts:
        p = re.sub(r'[\s\u3000]+', '', p).strip(' -_')
        if p and p not in out:
            out.append(p)
    return out


def parse_date(raw, year):
    s = clean(raw)
    if not s:
        return ''
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', s):
        return s
    m = re.search(r'(\d{4})\s*[年./-]\s*(\d{1,2})\s*[月./-]\s*(\d{1,2})', s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(y, mo, d).isoformat()
        except Exception:
            return ''
    m = re.search(r'(?<!\d)(\d{1,2})\s*[月./-]\s*(\d{1,2})(?!\d)', s)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        try:
            return date(int(year or datetime.now().year), mo, d).isoformat()
        except Exception:
            return ''
    return ''


def classify_adopt(raw):
    s = compact(raw)
    if not s:
        return 'pending'
    if '不采纳' in s or '不做' in s or s in ('否', '拒绝', '不同意'):
        return 'rejected'
    if '评估' in s or '待定' in s or '讨论' in s or s in ('/', '—', '-'):
        return 'pending'
    if '采纳' in s or s in ('是', '通过', '同意', '做'):
        return 'passed'
    return 'pending'


def classify_closed(raw):
    s = compact(raw)
    if not s or s in ('/', '—', '-', '否'):
        return False
    if '是' in s or '已闭环' in s or '闭环' == s or '完成' in s:
        return True
    return False


def suggest_mode(row):
    if row.get('adopt') == 'rejected':
        return 'rejected'
    if row.get('closed') or ('发布' in row.get('version_raw', '')):
        return 'completed'
    return 'pending'


def parse_workbook(path, year):
    try:
        from openpyxl import load_workbook
    except Exception:
        raise RuntimeError('缺少 openpyxl，无法读取 Excel。请使用平台自带 Python 启动。')
    wb = load_workbook(path, data_only=True, read_only=True)
    rows = []
    warnings = []
    try:
        for sheet_index, ws in enumerate(wb.worksheets):
            mapping, header_row, _ = find_header(ws)
            if not mapping:
                warnings.append('工作表「%s」没找到需求表头，已跳过。' % ws.title)
                continue
            if 'product' not in mapping:
                warnings.append('工作表「%s」没找到“模组类型/产品”列。' % ws.title)
            if 'content' not in mapping:
                warnings.append('工作表「%s」没找到“需求内容”列。' % ws.title)
            for row_index, row in enumerate(ws.iter_rows(min_row=header_row + 1), start=header_row + 1):
                def val(key):
                    col = mapping.get(key)
                    return clean(row[col - 1].value) if col and col - 1 < len(row) else ''

                title = val('title')
                content = val('content')
                if not title and not content:
                    continue
                products_raw = val('product')
                tokens = split_products(products_raw)
                expected_raw = val('expected')
                expected_date = parse_date(expected_raw, year)
                item = {
                    'uid': 'r%d_%d' % (sheet_index + 1, row_index),
                    'sheet': ws.title,
                    'row': row_index,
                    'seq_raw': val('seq'),
                    'title': title,
                    'content': content,
                    'products_raw': products_raw,
                    'product_tokens': tokens,
                    'expected_raw': expected_raw,
                    'expected_date': expected_date,
                    'customer': val('customer'),
                    'owner': val('owner'),
                    'adopt_raw': val('adopt'),
                    'adopt': classify_adopt(val('adopt')),
                    'version_raw': val('version'),
                    'closed_raw': val('closed'),
                    'closed': classify_closed(val('closed')),
                    'remark_raw': val('remark'),
                    'mode': 'auto',
                }
                item['suggested_mode'] = suggest_mode(item)
                rows.append(item)
                if expected_raw and not expected_date:
                    warnings.append('第 %s 行「%s」预计时间“%s”无法识别，已留空，可手工补。' %
                                    (row_index, title or '未命名', expected_raw))
    finally:
        wb.close()
    return rows, warnings


def normalize_product(token, products):
    s = compact(token).upper()
    if not s:
        return ''
    exact = [p['code'] for p in products if p['code'].upper() == s]
    if exact:
        return exact[0]
    starts = [p['code'] for p in products if s.startswith(p['code'].upper())]
    if len(starts) == 1:
        return starts[0]
    return ''


def normalize_user(raw, users):
    s = clean(raw)
    if not s:
        return ''
    for u in users:
        if s in (u['username'], u['display_name']):
            return u['username']
    for u in users:
        if s.lower() == (u['display_name'] or '').lower() or s.lower() == (u['username'] or '').lower():
            return u['username']
    return s


def next_numbers(db, table, product_codes):
    existing = {}
    try:
        rows = db.execute("SELECT no FROM %s WHERE COALESCE(no,'') LIKE '%%-REQ-%%'" % table).fetchall()
    except Exception:
        rows = []
    for r in rows:
        no = (r[0] or '').strip()
        m = re.match(r'^(.+?)-REQ-(\d+)$', no)
        if m:
            code = m.group(1)
            existing[code] = max(existing.get(code, 0), int(m.group(2)))
    counters = {code: existing.get(code, 0) for code in product_codes}
    for code in product_codes:
        counters.setdefault(code, existing.get(code, 0))
    return counters


def build_remark(row, line, batch_id, siblings):
    parts = [
        'V13来源：%s / %s / 第%s行' % (row.get('source_name', ''), row.get('sheet', ''), row.get('row', '')),
        '原始序号：%s' % (row.get('seq_raw') or '—'),
        '原模组类型：%s' % (row.get('products_raw') or '—'),
        '原采纳：%s' % (row.get('adopt_raw') or '—'),
        '原版本响应：%s' % (row.get('version_raw') or '—'),
        '原闭环：%s' % (row.get('closed_raw') or '—'),
    ]
    if row.get('remark_raw'):
        parts.append('原备注：%s' % row['remark_raw'])
    parts.append('同源组：%s' % row.get('group_id', ''))
    if len(siblings) > 1:
        parts.append('同源工单：%s' % '、'.join(siblings))
    parts.append('迁移批次：%s' % batch_id)
    return '；'.join(parts)


def effective_mode(row):
    mode = row.get('mode') or 'auto'
    if mode == 'auto':
        return row.get('suggested_mode') or 'pending'
    return mode


def validate_rows(rows, product_map, default_confirmer, products):
    users = load_users()
    product_codes = {p['code'] for p in products}
    valid = []
    issues = []
    for row in rows:
        errs = []
        if not clean(row.get('title')):
            errs.append('缺需求名称')
        if not clean(row.get('content')):
            errs.append('缺需求内容')
        tokens = row.get('product_tokens') or []
        mapped = []
        for token in tokens:
            target = product_map.get(token) or normalize_product(token, products)
            if not target:
                errs.append('产品“%s”未映射' % token)
            elif product_codes and target not in product_codes:
                errs.append('产品“%s”不在产品档案' % target)
            elif target not in mapped:
                mapped.append(target)
        if not tokens:
            errs.append('缺模组类型/产品')
        if not mapped:
            errs.append('没有可用产品')
        mode = effective_mode(row)
        if mode == 'pending':
            if not clean(row.get('owner')):
                errs.append('缺跟进人')
            if not clean(default_confirmer):
                errs.append('缺需求确认人')
        if errs:
            issues.append({'uid': row.get('uid'), 'title': row.get('title') or '未命名', 'issues': errs})
            continue
        valid.append({
            'row': row,
            'products': mapped,
            'mode': mode,
            'owner': normalize_user(row.get('owner'), users),
        })
    return valid, issues


def prepare_lines(valid, batch_id, default_confirmer, product_map):
    product_codes = sorted({p for item in valid for p in item['products']})
    users = load_users()
    confirmer_username = normalize_user(default_confirmer, users)
    # 先生成所有行，再分配号段
    groups = {}
    for item in valid:
        group_id = item['row'].get('group_id') or ('G-' + item['row'].get('uid', ''))
        groups.setdefault(group_id, []).append(item)
    lines = []
    for item in valid:
        row = item['row']
        group_id = row.get('group_id') or ('G-' + row.get('uid', ''))
        for code in item['products']:
            lines.append({
                'row': row,
                'group_id': group_id,
                'product_code': code,
                'mode': item['mode'],
                'owner': item['owner'],
                'confirmer': confirmer_username if item['mode'] == 'pending' else '',
                'source_name': row.get('source_name', ''),
            })
    con = sqlite3.connect(str(DEMAND_DB), timeout=30)
    try:
        counters = next_numbers(con, resolve_tables()['orders'], product_codes)
    finally:
        con.close()
    for line in lines:
        code = line['product_code']
        counters[code] = counters.get(code, 0) + 1
        line['no'] = '%s-REQ-%03d' % (code, counters[code])
    # 同源工单号
    for group_id, group_lines in groups.items():
        nos = [l['no'] for l in lines if l['group_id'] == group_id]
        for line in lines:
            if line['group_id'] == group_id:
                line['siblings'] = nos
    return lines


def insert_lines(db, lines, batch_id):
    tables = resolve_tables()
    orders = tables['orders']
    timeline = tables['timeline']
    now = now_text()
    today = date.today().isoformat()
    inserted = []
    skipped = []
    for line in lines:
        row = line['row']
        code = line['product_code']
        source_ref = 'V13|%s|%s|%s|%s|%s' % (
            row.get('source_name', ''), row.get('sheet', ''), row.get('row', ''),
            line.get('group_id', ''), code)
        exists = db.execute('SELECT id FROM %s WHERE source_ref=?' % orders, (source_ref,)).fetchone()
        if exists:
            skipped.append({'title': row.get('title'), 'product': code, 'reason': '已导入过，按来源跳过'})
            continue
        mode = line['mode']
        if mode == 'completed':
            status, review_result, accept_result = '已发布', 'passed', '达成'
            close_source = 'loop_confirm'
            close_reason = 'V13历史归档：原表已闭环/已发布'
        elif mode == 'rejected':
            status, review_result, accept_result = '已关闭', 'rejected', ''
            close_source = 'review_reject'
            close_reason = 'V13历史归档：原表不采纳'
        else:
            status, review_result, accept_result = '待评审', 'pending', ''
            close_source = ''
            close_reason = ''
        remark = build_remark(row, line, batch_id, line.get('siblings') or [line['no']])
        review_note = 'V13历史数据；原采纳=%s；原版本响应=%s；原闭环=%s' % (
            row.get('adopt_raw') or '—', row.get('version_raw') or '—', row.get('closed_raw') or '—')
        values = {
            'no': line['no'], 'title': clean(row.get('title')), 'source': '市场客户需求' if row.get('customer') else '其他',
            'source_ref': source_ref, 'product_code': code, 'customer_name': clean(row.get('customer')),
            'contact_name': '', 'remark': remark, 'demand_type': '其他', 'priority': '中',
            'description': clean(row.get('content')), 'acceptance': '',
            'proposer': line.get('owner') or '', 'raised_at': today,
            'expected_date': clean(row.get('expected_date')), 'review_mode': '普通需求',
            'confirmer': line.get('confirmer') or '', 'review_result': review_result,
            'review_note': review_note, 'reviewed_by': '', 'reviewed_at': now if mode != 'pending' else '',
            'owner': line.get('owner') or '', 'status': status,
            'accept_result': accept_result, 'accept_note': close_reason if mode == 'completed' else '',
            'accept_by': '', 'accept_at': '', 'close_reason': close_reason,
            'close_source': close_source, 'created_by': line.get('owner') or 'V13迁移',
            'created_at': now, 'updated_at': now,
        }
        cols = list(values.keys())
        sql = 'INSERT INTO %s (%s) VALUES (%s)' % (orders, ','.join(cols), ','.join(['?'] * len(cols)))
        cur = db.execute(sql, [values[c] for c in cols])
        oid = cur.lastrowid
        detail = 'V13历史迁入：%s / %s / 第%s行；原采纳=%s；原版本响应=%s；原闭环=%s；批次=%s；同源组=%s' % (
            row.get('source_name', ''), row.get('sheet', ''), row.get('row', ''),
            row.get('adopt_raw') or '—', row.get('version_raw') or '—',
            row.get('closed_raw') or '—', batch_id, line.get('group_id', ''))
        if mode != 'pending':
            detail += '；未经过V17评审/方案/测试流程，按历史归档处理'
        db.execute('INSERT INTO %s (order_id, action, detail, operator, created_at) VALUES (?,?,?,?,?)' % timeline,
                   (oid, '历史迁移', detail, '迁移工具', now))
        inserted.append({'id': oid, 'no': line['no'], 'title': values['title'],
                         'product': code, 'mode': mode, 'status': status})
    return inserted, skipped


def export_db(lines, batch_id):
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    base = OUT_DIR / ('需求迁移_' + ts)
    base.mkdir(parents=True, exist_ok=True)
    db_out = base / 'demand_order.db'
    src = sqlite3.connect(str(DEMAND_DB), timeout=30)
    out = sqlite3.connect(str(db_out))
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    con = sqlite3.connect(str(db_out))
    con.row_factory = sqlite3.Row
    try:
        con.execute('BEGIN IMMEDIATE')
        inserted, skipped = insert_lines(con, lines, batch_id)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    manifest = {
        'batch_id': batch_id,
        'created_at': now_text(),
        'snapshot_source': str(SNAPSHOT_META),
        'inserted': inserted,
        'skipped': skipped,
        'total_orders': len(inserted),
    }
    (base / '迁移清单.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    (base / '导入说明.txt').write_text(
        '需求迁移替换包（由独立工具生成，未修改平台目录）\n\n'
        '1. 停平台服务。\n'
        '2. 备份 app/data/demand_order.db 及 -wal/-shm 文件。\n'
        '3. 用本目录的 demand_order.db 替换 app/data/demand_order.db。\n'
        '4. 删除旧的 -wal/-shm 文件（如果有）。\n'
        '5. 启动平台，打开需求工单核对数量和详情。\n\n'
        '如果核对有问题，直接用第 2 步的备份恢复，平台数据不受工具影响。\n'
        '本库含业务数据，不要上传 GitHub 或公开链接。\n', encoding='utf-8')
    zip_path = base.with_suffix('.zip')
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as z:
        for f in base.iterdir():
            z.write(f, f.name)
    shutil.rmtree(base, ignore_errors=True)
    return zip_path, inserted, skipped, manifest


def batch_id_now():
    return 'MIG-' + datetime.now().strftime('%Y%m%d-%H%M%S')


@app.route('/')
def index():
    return Response(UI_FILE.read_text(encoding='utf-8'), mimetype='text/html; charset=utf-8')


@app.route('/api/status')
def api_status():
    return jsonify({'ok': True, 'snapshot': snapshot_info()})


@app.route('/api/snapshot', methods=['POST'])
def api_snapshot():
    data = request.get_json(silent=True) or {}
    root = (data.get('platform_root') or '').strip()
    if not root:
        return jsonify({'ok': False, 'error': '请填写平台根目录'}), 400
    try:
        import_snapshot(root)
        info = snapshot_info()
        return jsonify({'ok': True, 'snapshot': info, 'products': len(load_products()),
                        'users': len(load_users())})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/parse', methods=['POST'])
def api_parse():
    if not snapshot_ready():
        return jsonify({'ok': False, 'error': '请先导入平台数据快照，再解析旧表'}), 400
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'ok': False, 'error': '请选择 Excel 文件'}), 400
    if not f.filename.lower().endswith(('.xlsx', '.xlsm')):
        return jsonify({'ok': False, 'error': '只支持 .xlsx / .xlsm，请先另存为 Excel 格式'}), 400
    year = request.form.get('year') or str(datetime.now().year)
    safe_name = re.sub(r'[^\w\u4e00-\u9fa5.\-]+', '_', f.filename)
    path = WORK_DIR / ('upload_%s_%s' % (secrets.token_hex(4), safe_name))
    f.save(str(path))
    try:
        rows, warnings = parse_workbook(str(path), year)
        products = load_products()
        users = load_users()
        tokens = []
        counts = {}
        for r in rows:
            for t in r['product_tokens']:
                if t not in counts:
                    counts[t] = 0
                    tokens.append(t)
                counts[t] += 1
        auto_map = {}
        for t in tokens:
            auto_map[t] = normalize_product(t, products)
        return jsonify({
            'ok': True, 'rows': rows, 'warnings': warnings, 'products': products,
            'users': users, 'tokens': tokens, 'token_counts': counts, 'auto_map': auto_map,
            'source_name': f.filename, 'year': year,
        })
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    finally:
        try:
            path.unlink()
        except Exception:
            pass


@app.route('/api/run', methods=['POST'])
def api_run():
    if not snapshot_ready():
        return jsonify({'ok': False, 'error': '请先导入平台数据快照，再生成替换包'}), 400
    data = request.get_json(silent=True) or {}
    rows = data.get('rows') or []
    product_map = data.get('product_map') or {}
    confirmer = data.get('confirmer') or ''
    action = data.get('action') or 'export'
    if action != 'export':
        return jsonify({'ok': False, 'error': '独立版不直接写平台库，只生成替换包'}), 400
    if not rows:
        return jsonify({'ok': False, 'error': '没有可处理的数据'}), 400
    products = load_products()
    # 标记来源文件名
    source_name = data.get('source_name') or '旧需求表.xlsx'
    for r in rows:
        r['source_name'] = source_name
        if not r.get('group_id'):
            r['group_id'] = 'G-%s-%s' % (r.get('sheet', ''), r.get('row', ''))
    valid, issues = validate_rows(rows, product_map, confirmer, products)
    if not valid:
        return jsonify({'ok': False, 'error': '没有完全补齐的行', 'issues': issues}), 400
    batch = batch_id_now()
    lines = prepare_lines(valid, batch, confirmer, product_map)
    try:
        path, inserted, skipped, manifest = export_db(lines, batch)
        return jsonify({'ok': True, 'action': 'export', 'batch': batch,
                        'inserted': inserted, 'skipped': skipped, 'issues': issues,
                        'download': '/download/%s' % path.name, 'manifest': manifest})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/download/<path:name>')
def download(name):
    p = OUT_DIR / name
    if not p.is_file():
        return jsonify({'ok': False, 'error': '文件不存在'}), 404
    return send_file(str(p), as_attachment=True, download_name=name)


def pick_port(start):
    for p in range(start, start + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(('127.0.0.1', p))
                return p
            except OSError:
                continue
    return start


def main():
    port = pick_port(int(os.environ.get('DEMAND_MIGRATE_PORT', '5057')))
    url = 'http://127.0.0.1:%d/' % port
    print('需求历史迁移工具已启动：' + url)
    print('工作目录：' + str(TOOL_DIR))
    print('数据快照：' + ('已导入' if snapshot_ready() else '未导入（请在页面里导入平台数据快照）'))
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        from waitress import serve
        serve(app, host='127.0.0.1', port=port, threads=4)
    except Exception:
        app.run(host='127.0.0.1', port=port, threaded=True)


if __name__ == '__main__':
    main()
