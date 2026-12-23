# -*- coding: utf-8 -*-
"""为演示数据包补齐部门测试样例产物文件。

只处理 file_center 中登记的 demo_*.zip / demo_*.pdf，生成可下载、可核验的样例文件，
让资料中心完整性核验在演示环境也是 0 缺失。正式环境仍以真实上传文件为准。
"""
import io
import json
import os
import sqlite3
import zipfile
from datetime import datetime

from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(APP, 'data', 'file_center.db')


def _rows():
    if not os.path.isfile(DB):
        return []
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(
            "SELECT id,title,stored_path FROM fc_files "
            "WHERE status='missing' AND stored_path LIKE '%demo\\_%' ESCAPE '\\' "
            "ORDER BY id")]
    finally:
        con.close()


def _meta(row):
    title = row.get('title') or ''
    base = os.path.basename(row.get('stored_path') or '')
    product = title.split('_')[0] if '_' in title else '演示产品'
    version = title.split('_')[1] if title.count('_') >= 2 else '演示版本'
    batch = title.rsplit(' · ', 1)[-1] if ' · ' in title else ''
    return base, product, version, batch


def _make_zip(path, row):
    base, product, version, batch = _meta(row)
    manifest = {
        '说明': '业务运转系统演示数据包内置样例，仅用于下载与完整性核验演示。',
        '产品': product, '版本': version, '批次': batch,
        '文件': base, '生成时间': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }
    readme = (
        '业务运转系统 · 部门测试样例主包\n'
        '产品：%s\n版本：%s\n批次：%s\n\n'
        '本文件为演示数据，用于验证转测包上传、下载、哈希核验与审计回溯链路；'
        '不代表真实研发交付物。正式使用时请替换为研发实际提供的安装包。\n'
    ) % (product, version, batch)
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('README.txt', readme)
        z.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))


def _make_pdf(path, row):
    _base, product, version, batch = _meta(row)
    pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setFont('STSong-Light', 18)
    c.drawString(56, 780, '部门测试自测记录（演示样例）')
    c.setFont('STSong-Light', 11)
    lines = [
        '产品：%s' % product,
        '版本：%s' % version,
        '批次：%s' % batch,
        '',
        '说明：本文件由业务运转系统演示数据包生成，仅用于验证资料下载、',
        'SHA256 完整性核验与审计回溯链路，不代表真实测试结论。',
        '',
        '正式环境请以测试负责人上传的自测记录为准。',
    ]
    y = 740
    for line in lines:
        c.drawString(56, y, line)
        y -= 22
    c.showPage()
    c.save()
    with open(path, 'wb') as f:
        f.write(buf.getvalue())


def main():
    made = 0
    for row in _rows():
        path = os.path.join(APP, (row.get('stored_path') or '').replace('/', os.sep))
        if os.path.isfile(path):
            continue
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if path.lower().endswith('.zip'):
            _make_zip(path, row)
        elif path.lower().endswith('.pdf'):
            _make_pdf(path, row)
        else:
            with open(path, 'wb') as f:
                f.write(b'demo artifact\n')
        made += 1
    print('generated %d demo artifacts' % made)


if __name__ == '__main__':
    main()
