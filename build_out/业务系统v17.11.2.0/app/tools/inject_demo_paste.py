#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给演示库注入真实的贴图样本（[图N] + paste_images + paste_links + 落盘文件）。

背景：早期演示包只有 1×1 的占位 PNG（paste-token-1/2，51 字节），正文里没有任何
[图N]，所以「贴图 / 图被收走 / 缩略图删除」这类链路在演示数据上无法验收。

本脚本幂等：token 已存在则跳过；重复执行不会重复插行、不会重复追加正文。

用法：
    python3 app/tools/inject_demo_paste.py --app /tmp/demo/业务系统vX/app
"""
import argparse
import os
import sqlite3
import sys
import zlib
import struct
from datetime import datetime

PALETTE = {
    'bg': '#f6f8fc', 'line': '#7aa7e0', 'ink': '#1f3b63',
    'sub': '#40566f', 'accent': '#1d6ff2', 'warn': '#d9534f', 'ok': '#2e9e5b',
}


def _font(size, bold=False):
    from PIL import ImageFont
    cands = [
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc' if bold else
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
    ]
    for p in cands:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    return ImageFont.load_default()


def draw_protocol(path):
    from PIL import Image, ImageDraw
    W, H = 760, 420
    img = Image.new('RGB', (W, H), PALETTE['bg'])
    d = ImageDraw.Draw(img)
    d.rectangle([12, 12, W - 12, H - 12], outline=PALETTE['line'], width=2)
    d.text((32, 26), '协议帧结构（v2.1 保持不变）', font=_font(24, True), fill=PALETTE['ink'])
    y = 96
    fields = [('帧头 0xEB90', 130), ('长度', 70), ('命令字', 90), ('Payload', 210), ('CRC16', 110)]
    x = 40
    for name, w in fields:
        d.rectangle([x, y, x + w, y + 70], outline=PALETTE['accent'], width=2, fill='#eaf1fd')
        d.text((x + 10, y + 24), name.split(' ')[0], font=_font(18), fill=PALETTE['ink'])
        x += w
    d.text((40, 200), '· 帧头 0xEB90 / 大端序', font=_font(18), fill=PALETTE['sub'])
    d.text((40, 232), '· Payload 上限 512 字节，超长分包', font=_font(18), fill=PALETTE['sub'])
    d.text((40, 264), '· CRC16-CCITT，覆盖长度到 Payload', font=_font(18), fill=PALETTE['sub'])
    d.text((40, 330), '备注：新需求只加命令字，不改帧头与 CRC 规则', font=_font(17), fill=PALETTE['ok'])
    img.save(path, 'PNG')


def draw_scene(path):
    from PIL import Image, ImageDraw
    W, H = 760, 460
    img = Image.new('RGB', (W, H), '#fbfaf7')
    d = ImageDraw.Draw(img)
    d.rectangle([12, 12, W - 12, H - 12], outline='#c9c2b4', width=2)
    d.text((32, 24), '现场照片：上电后指示灯常红', font=_font(24, True), fill=PALETTE['ink'])
    # 简易模组板
    d.rectangle([60, 100, 420, 300], outline='#9aa3ad', width=3, fill='#e9edf2')
    d.rectangle([90, 130, 220, 210], outline='#b6bec8', width=2, fill='#d8dee6')
    d.text((100, 156), '通信模组', font=_font(18), fill=PALETTE['sub'])
    d.ellipse([300, 150, 344, 194], fill=PALETTE['warn'], outline='#a33')
    d.text((355, 158), 'LED1 常红', font=_font(18), fill=PALETTE['warn'])
    d.ellipse([300, 220, 344, 264], fill='#3a7', outline='#285')
    d.text((355, 228), 'LED2 常绿', font=_font(18), fill=PALETTE['sub'])
    d.text((60, 340), '现象：插入 SIM 卡上电，30 秒后 LED1 仍常红，AT+CPIN? 返回 ERROR', font=_font(17), fill=PALETTE['sub'])
    img.save(path, 'PNG')


def draw_topology(path):
    from PIL import Image, ImageDraw
    W, H = 760, 380
    img = Image.new('RGB', (W, H), PALETTE['bg'])
    d = ImageDraw.Draw(img)
    d.rectangle([12, 12, W - 12, H - 12], outline=PALETTE['line'], width=2)
    d.text((32, 24), '测试拓扑：DUT — 串口板 — PC', font=_font(24, True), fill=PALETTE['ink'])
    boxes = [(60, 'DUT 模组'), (300, '串口转接板'), (540, '测试 PC')]
    for x, name in boxes:
        d.rectangle([x, 150, x + 170, 230], outline=PALETTE['accent'], width=2, fill='#eaf1fd')
        d.text((x + 18, 180), name, font=_font(18), fill=PALETTE['ink'])
    d.line([230, 190, 300, 190], fill=PALETTE['accent'], width=3)
    d.line([470, 190, 540, 190], fill=PALETTE['accent'], width=3)
    d.text((60, 270), '串口 115200 8N1，PC 侧脚本持续发 AT 指令并记录返回', font=_font(17), fill=PALETTE['sub'])
    img.save(path, 'PNG')


def draw_log(path):
    from PIL import Image, ImageDraw
    W, H = 760, 400
    img = Image.new('RGB', (W, H), '#12161c')
    d = ImageDraw.Draw(img)
    d.text((24, 20), '现场日志片段（复现步骤）', font=_font(22, True), fill='#e8eef7')
    lines = [
        '+AT\r',
        'OK',
        '+CPIN?\r',
        'ERROR',
        '+CSQ\r',
        '+CSQ: 99,99',
        'OK',
        '// 结论：SIM 未识别，CSQ 无效，需硬件侧确认卡座',
    ]
    y = 80
    for ln in lines:
        color = '#7fd18a' if ln.startswith('+') or ln.startswith('O') else '#d9534f'
        if ln.startswith('//'):
            color = '#f0c36d'
        d.text((30, y), ln, font=_font(17), fill=color)
        y += 36
    img.save(path, 'PNG')


SAMPLES = [
    # (token, orig_name, drawer, ref_type, ref_id, field, marker_text, anchor_text)
    ('demo-paste-1', '协议帧结构.png', draw_protocol, 'demand', 1238, 'dev_plan',
     '按上一版协议保持不变，只新增命令字[图1]', '接口按上一版协议保持不变'),
    ('demo-paste-2', '现场指示灯.png', draw_scene, 'demand', 1239, 'dev_plan',
     '上电后指示灯常红，见现场图[图1]', '方案：'),
    ('demo-paste-3', '测试拓扑.png', draw_topology, 'demand', 1308, 'test_plan_note',
     '按该拓扑执行串口用例[图1]', '测试拓扑：'),
    ('demo-paste-4', '现场日志.png', draw_log, 'defect', None, 'reproduce_steps',
     '3. 抓取串口日志，见下图[图1]', '2. '),
]


def now_str():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def month_dir(app_dir):
    p = os.path.join(app_dir, 'data', 'paste_uploads')
    os.makedirs(p, exist_ok=True)
    return p


def pick_defect(biz_db):
    con = sqlite3.connect(biz_db)
    row = con.execute(
        "SELECT id FROM qt_defects WHERE status NOT IN ('已关闭','已解决') ORDER BY id LIMIT 1"
    ).fetchone()
    con.close()
    return row[0] if row else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--app', required=True, help='演示包 app 目录')
    args = ap.parse_args()
    app_dir = os.path.abspath(args.app)
    data = os.path.join(app_dir, 'data')
    biz = os.path.join(app_dir, 'business.db')
    demand = os.path.join(data, 'demand_order.db')
    dept = os.path.join(data, 'dept_testing.db')
    for p in (biz, demand, dept):
        if not os.path.exists(p):
            sys.exit('缺少数据库：%s' % p)
    try:
        import PIL  # noqa
    except Exception:
        sys.exit('需要 Pillow（pip install pillow）')

    # 0. 演示库首次运行可能还没建贴图表：先按运行时同一份 schema 建好，保证脚本可重复执行
    con = sqlite3.connect(biz)
    con.executescript('''
        CREATE TABLE IF NOT EXISTS paste_images (
            id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT UNIQUE, owner TEXT, orig_name TEXT,
            stored TEXT, mime TEXT, size INTEGER DEFAULT 0, created_at TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS paste_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT, ref_type TEXT, ref_id INTEGER,
            field TEXT, seq INTEGER DEFAULT 0, created_at TEXT DEFAULT '');
        CREATE INDEX IF NOT EXISTS idx_paste_links_ref ON paste_links(ref_type, ref_id, field, seq);
    ''')
    con.commit()

    # 1. 清理 1×1 占位图（旧演示数据）
    for token, stored in con.execute(
            "SELECT token, stored FROM paste_images WHERE size < 200").fetchall():
        con.execute('DELETE FROM paste_links WHERE token=?', (token,))
        con.execute('DELETE FROM paste_images WHERE token=?', (token,))
        f = os.path.join(app_dir, 'data', 'paste_uploads', stored)
        if os.path.exists(f):
            os.remove(f)
        print('清理占位图', token)
    con.commit()

    # 2. 画图 + 落库
    up = month_dir(app_dir)
    defect_id = pick_defect(dept)
    for token, orig, drawer, ref_type, ref_id, field, text, anchor in SAMPLES:
        if ref_type == 'defect':
            ref_id = defect_id
        if ref_id is None:
            print('跳过（找不到样本记录）', token)
            continue
        stored = token.replace('-', '_') + '.png'
        fpath = os.path.join(up, stored)
        drawer(fpath)
        size = os.path.getsize(fpath)
        row = con.execute('SELECT id FROM paste_images WHERE token=?', (token,)).fetchone()
        if row:
            con.execute('UPDATE paste_images SET stored=?, size=?, orig_name=? WHERE token=?',
                        (stored, size, orig, token))
        else:
            con.execute('INSERT INTO paste_images(token,owner,orig_name,stored,mime,size,created_at) '
                        'VALUES (?,?,?,?,?,?,?)',
                        (token, 'admin', orig, stored, 'image/png', size, now_str()))
        con.execute('DELETE FROM paste_links WHERE ref_type=? AND ref_id=? AND field=?',
                    (ref_type, ref_id, field))
        con.execute('INSERT INTO paste_links(token,ref_type,ref_id,field,seq,created_at) '
                    'VALUES (?,?,?,?,?,?)', (token, ref_type, ref_id, field, 1, now_str()))
        con.commit()
        print('绑定', token, '->', ref_type, ref_id, field, stored, size, 'B')

    # 3. 正文补 [图1]（幂等）
    def patch_demand(order_id, field, text):
        d = sqlite3.connect(demand)
        d.row_factory = sqlite3.Row
        row = d.execute('SELECT * FROM demand_order_schemes WHERE order_id=? AND is_current=1',
                        (order_id,)).fetchone()
        if not row:
            d.execute('INSERT INTO demand_order_schemes(order_id, level, dev_plan, is_current) '
                      "VALUES (?, 'L2', ?, 1)", (order_id, text))
            d.commit()
            print('新建当前方案行', order_id, field)
            d.close()
            return
        cur = row[field] or ''
        if '[图1]' in cur:
            print('正文已有标记，跳过', order_id, field)
            return
        body = (cur.rstrip() + '\n' + text) if cur.strip() else text
        d.execute('UPDATE demand_order_schemes SET %s=? WHERE id=?' % field, (body, row['id']))
        d.commit()
        print('正文已补标记', order_id, field)
        d.close()

    patch_demand(1238, 'dev_plan', SAMPLES[0][6])
    patch_demand(1239, 'dev_plan', SAMPLES[1][6])
    patch_demand(1308, 'test_plan_note', SAMPLES[2][6])

    if defect_id:
        dd = sqlite3.connect(dept)
        dd.row_factory = sqlite3.Row
        row = dd.execute('SELECT reproduce_steps FROM qt_defects WHERE id=?', (defect_id,)).fetchone()
        cur = (row['reproduce_steps'] or '') if row else ''
        if '[图1]' not in cur:
            body = (cur.rstrip() + '\n' + SAMPLES[3][6]) if cur.strip() else '1. 上电\n2. 观察\n' + SAMPLES[3][6]
            dd.execute('UPDATE qt_defects SET reproduce_steps=? WHERE id=?', (body, defect_id))
            dd.commit()
            print('缺陷正文已补标记', defect_id)
        dd.close()

    con.close()
    print('完成')


if __name__ == '__main__':
    main()
