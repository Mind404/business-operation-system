# -*- coding: utf-8 -*-
"""数据库结构指纹（v17.11.0.1）

用途：证明“只在代码/模板层改，没动库结构”。升级前后各跑一次，结构部分必须完全一致，
变的只能是行数（演示样本）。

    python3 app/tools/schema_fingerprint.py --app <目录> --out before.json
    python3 app/tools/schema_fingerprint.py --app <目录> --out after.json
    python3 app/tools/schema_fingerprint.py --compare before.json after.json
"""
import argparse
import glob
import json
import os
import sqlite3
import sys


def fingerprint(app_dir):
    out = {}
    pat = os.path.join(app_dir, 'data', '*.db')
    if not glob.glob(pat):
        pat = os.path.join(app_dir, '*.db')  # 直接给 data 目录也能用
    for path in sorted(glob.glob(pat)):
        name = os.path.basename(path)
        con = sqlite3.connect(path)
        con.row_factory = sqlite3.Row
        tables = {}
        for t in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            table = t['name']
            cols = [[c['name'], (c['type'] or '').upper(), int(c['notnull']), c['dflt_value']]
                    for c in con.execute('PRAGMA table_info("%s")' % table)]
            idx = [[i['name'], int(i['unique'])] for i in
                   con.execute('PRAGMA index_list("%s")' % table)]
            try:
                rows = con.execute('SELECT COUNT(*) FROM "%s"' % table).fetchone()[0]
            except sqlite3.Error:
                rows = -1
            tables[table] = {'columns': cols, 'indexes': sorted(idx), 'rows': rows}
        con.close()
        out[name] = tables
    return out


def structure(fp):
    return {db: {t: {'columns': v['columns'], 'indexes': v['indexes']} for t, v in tabs.items()}
            for db, tabs in fp.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--app')
    ap.add_argument('--out')
    ap.add_argument('--compare', nargs=2)
    args = ap.parse_args()
    if args.compare:
        a = json.load(open(args.compare[0], encoding='utf-8'))
        b = json.load(open(args.compare[1], encoding='utf-8'))
        sa, sb = structure(a), structure(b)
        diff = []
        for db in sorted(set(sa) | set(sb)):
            ta, tb = sa.get(db, {}), sb.get(db, {})
            for t in sorted(set(ta) | set(tb)):
                if t not in ta:
                    diff.append('新增表 %s.%s' % (db, t))
                elif t not in tb:
                    diff.append('删除表 %s.%s' % (db, t))
                elif ta[t] != tb[t]:
                    diff.append('表结构变化 %s.%s' % (db, t))
        print('结构差异：%d 处' % len(diff))
        for d in diff:
            print('  - ' + d)
        print('\n行数变化（只应出现在演示样本表）：')
        changed = 0
        for db in sorted(set(a) & set(b)):
            for t in sorted(set(a[db]) & set(b[db])):
                ra, rb = a[db][t]['rows'], b[db][t]['rows']
                if ra != rb:
                    changed += 1
                    print('  %s.%s  %d → %d' % (db, t, ra, rb))
        if not changed:
            print('  无')
        return 0 if not diff else 1
    if not (args.app and args.out):
        ap.error('要么给 --app + --out，要么给 --compare 两个文件')
    fp = fingerprint(os.path.abspath(args.app))
    json.dump(fp, open(args.out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1, sort_keys=True)
    print('已写入 %s：%d 个库，%d 张表' % (args.out, len(fp), sum(len(v) for v in fp.values())))
    return 0


if __name__ == '__main__':
    sys.exit(main())
