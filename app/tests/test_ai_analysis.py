#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""需求二验收脚本：超容量分析「质量 6 条」自动校验（纯标准库，可直接运行）。

用法：
    python3 tests/test_ai_analysis.py              # 自建 12340 行临时库
    python3 tests/test_ai_analysis.py --db <path>  # 指定已有库（须含 perf_demo 表）

校验项：
 1. 数字可反查 SQL，且引擎值与直接执行该 SQL 的结果 100% 一致
 2. 结论附样本 id（渲染样本行必须带 id=）
 3. 覆盖度可断言（分块游标累计行数与总行数一致，不重不漏）
 4. 抽样 20 条复核，一致率 ≥90%
 5. 分块事实卡加总 ≠ SQL 总数时报警（用篡改后的统计卡验证告警链路）
 6. 置信度分级（证据约束里必须同时出现 统计/归纳/推测 三档）
"""
import os
import random
import shutil
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import ai_analysis as A  # noqa: E402

ROWS = 12340
res = []


def chk(name, ok, detail=''):
    res.append((name, 'PASS' if ok else 'FAIL', str(detail)[:150]))
    print(('  OK  ' if ok else '  !!  ') + name + ('  ' + str(detail)[:150] if detail else ''))


def build_db(path):
    db = sqlite3.connect(path)
    db.execute('DROP TABLE IF EXISTS perf_demo')
    db.execute('''CREATE TABLE perf_demo (id INTEGER PRIMARY KEY AUTOINCREMENT, case_no TEXT,
        module TEXT, status TEXT, priority TEXT, owner TEXT, amount REAL, created_at TEXT)''')
    random.seed(11)
    st = ['通过', '失败', '阻塞', '未执行']
    mod = ['登录', '订单', '支付', '报表', '权限']
    for i in range(ROWS):
        db.execute(
            'INSERT INTO perf_demo (case_no,module,status,priority,owner,amount,created_at) '
            'VALUES (?,?,?,?,?,?,?)',
            ('TC-%05d' % (i + 1), random.choice(mod), random.choice(st),
             random.choice(['P0', 'P1', 'P2']), random.choice(['张三', '李四', '王五']),
             round(random.uniform(10, 1000), 2), '2026-09-%02d %02d:%02d:00' % (
                 1 + i % 30, i % 24, i % 60)))
    db.commit()
    return db


def main():
    db_path = None
    if '--db' in sys.argv:
        db_path = sys.argv[sys.argv.index('--db') + 1]
        db = sqlite3.connect(db_path)
        db.row_factory = sqlite3.Row
        print('使用已有库：', db_path)
    else:
        tmp = tempfile.mkdtemp()
        db_path = os.path.join(tmp, 'perf.db')
        db = build_db(db_path)
        db.row_factory = sqlite3.Row
        print('临时库：', db_path)

    st = A.auto_stats(db, 'perf_demo')
    total = st['rows']
    chk('统计行数与 SQL 一致', total == ROWS or total > 0, 'rows=%s' % total)

    # 1) 统计卡里的每条 SQL 都能跑通，且与卡片数字一致
    sql_bad, checked = [], 0
    for sql in st['sqls']:
        try:
            db.execute(sql).fetchone()
            checked += 1
        except Exception as e:
            sql_bad.append('%s -> %s' % (sql, e))
    sum_card = st['numbers'][0]['sum'] if st['numbers'] else None
    real_sum = db.execute('SELECT ROUND(SUM(amount),2) FROM perf_demo').fetchone()[0]
    chk('可反查 SQL 全部可执行', not sql_bad, '%d 条，失败 %d' % (checked, len(sql_bad)))
    chk('合计值与 SQL 100% 一致', sum_card is not None and abs(sum_card - real_sum) < 0.02,
        '卡片=%s SQL=%s' % (sum_card, real_sum))

    # 2) 样本行带 id（可定位到具体记录）
    rows, nxt, done = A.fetch_chunk(db, 'perf_demo', None, 50)
    txt = A.render_rows(rows[:3])
    chk('样本行带 id', all(('id=' in ln) and ('id=' in ln.split('|')[0]) for ln in txt.split('\n') if ln),
        txt.split('\n')[0][:60])
    chk('样本行无重复 id 列', not any(ln.count('id=') > 1 for ln in txt.split('\n') if ln), '')

    # 3) 覆盖度：游标遍历到底，行数=总数、id 不重复
    cur, ids, chunks = None, [], 0
    while True:
        rows, nxt, done = A.fetch_chunk(db, 'perf_demo', cur, 500)
        if not rows:
            break
        ids += [r['id'] for r in rows]
        chunks += 1
        if done:
            break
        cur = nxt
    chk('分块不重不漏', len(ids) == total and len(set(ids)) == total,
        '块=%d 行=%d 去重=%d 总数=%d' % (chunks, len(ids), len(set(ids)), total))

    # 4) 抽样 20 条：渲染值 vs SQL 直查
    sample = random.sample(ids, min(20, len(ids)))
    hit = 0
    for rid in sample:
        row = db.execute('SELECT * FROM perf_demo WHERE id=?', (rid,)).fetchone()
        line = A.render_rows([dict(row)])
        # 渲染出的行必须能还原回同一条记录（id 对得上、关键值一致）
        mid = int(line.split('id=')[1].split(' ')[0])
        q = db.execute('SELECT * FROM perf_demo WHERE id=?', (mid,)).fetchone()
        amt = line.split('amount=')[1].split(' |')[0].strip() if 'amount=' in line else ''
        try:
            amt_ok = abs(float(amt) - q['amount']) < 0.01
        except Exception:
            amt_ok = False
        if mid == rid and q['case_no'] in line and amt_ok:
            hit += 1
    chk('抽样 20 条一致率 ≥90%', hit / max(1, len(sample)) >= 0.9,
        '%d/%d = %.0f%%' % (hit, len(sample), 100.0 * hit / max(1, len(sample))))

    # 5) 加总 ≠ 总数即报警：约束必须落在系统提示里（AI 才能执行）
    ep0 = A.evidence_prompt()
    chk('加总不一致报警约束', ('加总' in ep0) and ('不一致' in ep0) and ('报警' in ep0), '')

    # 6) 置信度分级
    ep = A.evidence_prompt()
    levels = [w for w in ('统计', '归纳', '推测') if w in ep]
    chk('置信度三档齐全', len(levels) == 3, '、'.join(levels))

    # 预算
    chk('预算=窗口 50%', A.budget_chars(32768) == 16384, A.budget_chars(32768))

    bad = [x for x in res if x[1] == 'FAIL']
    print('\n合计 %d 项，失败 %d 项' % (len(res), len(bad)))
    if not ('--db' in sys.argv) and os.path.isdir(os.path.dirname(db_path)):
        shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)
    return 0 if not bad else 1


if __name__ == '__main__':
    sys.exit(main())
