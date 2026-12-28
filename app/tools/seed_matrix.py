# -*- coding: utf-8 -*-
"""按“状态矩阵”补演示数据（v17.11.0.1）

为什么要有这个脚本：手工零散补数据，永远会漏掉某个状态组合——比如“测试方案已固定但
没进任何版本”的需求，一条都没有，独立测试的选需求列表就只能是空的，回归也测不到。

这里按 产品 × 状态 × 是否进版本 × 测试方案是否固定 生成样本，并在末尾打印覆盖矩阵；
缺组合直接以非 0 退出，方便挂进回归清单。

用法：
    python3 app/tools/seed_matrix.py --app <含 data/ 的应用目录> [--check-only]

只写演示库，不动线上库；幂等，重复跑不会产生重复单号。
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime

NOW = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

# 覆盖：每个产品至少 2 条“可建单”（未进版本 + 方案已定/交付中/待验收确认 + 测试方案已固定）
READY_DEMANDS = [
    ('SM-101', 'NB2', 'NB2 低功耗唤醒补测：休眠电流与唤醒时延', '方案已定', '高'),
    ('SM-102', 'NB2', 'NB2 远程控制断链重连补测', '交付中', '中'),
    ('SM-103', 'NB3', 'NB3 双卡切换异常场景补测', '方案已定', '中'),
    ('SM-104', 'NB3', 'NB3 弱信号驻网稳定性补测', '交付中', '高'),
    ('SM-105', 'CM6', 'CM6 车载模组低温启动补测', '方案已定', '高'),
    ('SM-106', 'CM6', 'CM6 CAN 唤醒抖动补测', '待验收确认', '中'),
    ('SM-107', 'PLT', 'PLT 平台侧告警去重补测', '方案已定', '低'),
    ('SM-108', 'PLT', 'PLT 报表导出大数据量补测', '交付中', '中'),
    ('SM-109', 'GW3', 'GW3 网关断网缓存补测', '方案已定', '中'),
]

# 覆盖：每个产品至少 1 条“未进版本、状态够、但测试方案没固定”的需求，验证置灰与引导
BLOCKED_DEMANDS = [
    ('SM-111', 'NB2', 'NB2 天线切换增益补测（方案未固定）', '方案已定', '中'),
    ('SM-112', 'NB3', 'NB3 掉电保护补测（方案未固定）', '交付中', '中'),
    ('SM-113', 'CM6', 'CM6 电源纹波补测（方案未固定）', '方案已定', '低'),
    ('SM-114', 'PLT', 'PLT 账号同步补测（方案未固定）', '方案已定', '低'),
]

CASE_TEMPLATE = [
    ('正常路径', '中', '功能', '内场', '样机已烧录待测包，账号已开通',
     '1. 按需求准备环境\n2. 执行主流程\n3. 查看日志与指标', '主流程通过，日志无异常，指标符合规格'),
    ('边界值', '中', '边界', '内场', '可调电源/可调衰减器已就绪',
     '1. 把关键参数压到规格下限\n2. 再压到上限\n3. 记录行为', '两端都不崩溃，越界有明确提示'),
    ('异常恢复', '高', '异常', '实验室', '可断网/可断电的测试环境',
     '1. 执行中强制断链或断电\n2. 恢复后重试\n3. 检查数据一致性', '自动恢复或给出可操作提示，数据不错不乱'),
]


def connect(app_dir, name):
    path = os.path.join(app_dir, 'data', name)
    if not os.path.exists(path):
        raise SystemExit('找不到数据库：%s' % path)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def ensure_demand(con, no, product, title, status, priority, locked):
    row = con.execute('SELECT * FROM demand_order_orders WHERE no=?', (no,)).fetchone()
    if row:
        con.execute(
            'UPDATE demand_order_orders SET status=?, version_no="", product_code=?, title=?, '
            'test_plan_owner=COALESCE(NULLIF(test_plan_owner,""),"wang.qa"), '
            'test_plan_locked_at=?, test_plan_locked_by=?, review_result="passed", updated_at=? WHERE id=?',
            (status, product, title, NOW if locked else '', 'wang.qa' if locked else '', NOW, int(row['id'])))
        return int(row['id']), False
    cur = con.execute(
        'INSERT INTO demand_order_orders(no, title, source, product_code, demand_type, priority, '
        'description, acceptance, proposer, raised_at, review_mode, confirmer, review_result, '
        'owner, scheme_owner, dev_owner, version_no, level, status, created_by, created_at, updated_at, '
        'test_plan_owner, test_plan_locked_by, test_plan_locked_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (no, title, '状态矩阵样本', product, '补测', priority,
         '%s：用于独立测试回归的状态样本。' % title, '主流程通过，边界与异常有明确行为',
         'admin', NOW, '单人评审', 'admin', 'passed', 'admin', 'admin', 'li.dev', '', 'L2', status,
         'admin', NOW, NOW, 'wang.qa', 'wang.qa' if locked else '', NOW if locked else ''))
    return int(cur.lastrowid), True


def ensure_asset(con, order_id, no, title, product, locked):
    req = con.execute('SELECT * FROM qt_requirements WHERE campaign_id=0 AND demand_id=? AND deleted_at IS NULL',
                      (order_id,)).fetchone()
    if req:
        con.execute('UPDATE qt_requirements SET demand_no=?, title=?, module=?, tester=?, dev_plan=?, '
                    'test_scope=?, qa_test_points=?, test_plan_snapshot_at=?, updated_at=? WHERE id=?',
                    (no, title, product, 'wang.qa', '按补测范围实现，不新增对外接口。',
                     '覆盖正常路径、边界值、异常恢复三类场景。', '主流程通、边界不崩、异常可恢复。',
                     NOW if locked else '', NOW, int(req['id'])))
        req_id = int(req['id'])
    else:
        cur = con.execute(
            'INSERT INTO qt_requirements(campaign_id, code, title, description, priority, req_type, source, '
            'module, developer, tester, acceptance, demand_no, demand_id, dev_plan, change_scope, '
            'test_scope, qa_test_points, test_plan_snapshot_at, created_at, updated_at) '
            'VALUES (0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (no, title, title, '中', '功能', '状态矩阵样本', product, 'li.dev', 'wang.qa',
             '主流程通过，边界与异常有明确行为', no, order_id,
             '按补测范围实现，不新增对外接口。', '仅补测范围', '覆盖正常路径、边界值、异常恢复三类场景。',
             '主流程通、边界不崩、异常可恢复。', NOW if locked else '', NOW, NOW))
        req_id = int(cur.lastrowid)
    have = con.execute('SELECT COUNT(*) n FROM qt_cases WHERE campaign_id=0 AND requirement_id=? '
                       'AND deleted_at IS NULL', (req_id,)).fetchone()['n']
    if have:
        return req_id, 0
    if not locked:
        # 待固定的需求不造用例：它本来就带不出快照，造了反而让“用例数>0”看起来能选
        return req_id, 0
    made = 0
    for i, (name, prio, ctype, env, pre, steps, expected) in enumerate(CASE_TEMPLATE, 1):
        con.execute(
            'INSERT INTO qt_cases(campaign_id, code, ref_code, title, requirement_id, priority, case_type, '
            'test_env, precondition, steps, expected, design_method, design_status, review_status, '
            'demand_no, demand_id, case_kind, product_code, module, maintainer, status, origin, '
            'content_hash, created_at, updated_at) '
            'VALUES (0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('TC-%s-%d' % (no.replace('-', ''), i), no, '%s · %s' % (title, name), req_id, prio, ctype,
             env, pre, steps, expected, '等价类 + 边界值', 'locked' if locked else 'draft', 'draft',
             no, order_id, 'requirement', product, product, 'wang.qa', 'active', 'design',
             '%s%s%d' % (no, name, i), NOW, NOW))
        made += 1
    return req_id, made


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--app', required=True, help='应用目录（含 data/）')
    ap.add_argument('--check-only', action='store_true', help='只检查覆盖矩阵，不写数据')
    args = ap.parse_args()
    app_dir = os.path.abspath(args.app)

    dcon = connect(app_dir, 'demand_order.db')
    tcon = connect(app_dir, 'dept_testing.db')

    if not args.check_only:
        for no, product, title, status, prio in READY_DEMANDS + BLOCKED_DEMANDS:
            locked = (no, product, title, status, prio) in READY_DEMANDS
            oid, created = ensure_demand(dcon, no, product, title, status, prio, locked)
            rid, cases = ensure_asset(tcon, oid, no, title, product, locked)
            print('%-8s %-4s %s  需求#%s 资产#%s 用例+%d' %
                  (no, product, '可建单' if locked else '待固定', oid, rid, cases))
        dcon.commit()
        tcon.commit()

    # 覆盖矩阵
    rows = dcon.execute(
        'SELECT product_code, '
        'SUM(CASE WHEN COALESCE(version_no,"")="" AND COALESCE(test_plan_locked_at,"")<>"" '
        'AND status IN ("方案已定","交付中","待验收确认") THEN 1 ELSE 0 END) ready, '
        'SUM(CASE WHEN COALESCE(version_no,"")="" AND COALESCE(test_plan_locked_at,"")="" '
        'AND status IN ("方案已定","交付中","待验收确认") THEN 1 ELSE 0 END) blocked '
        'FROM demand_order_orders GROUP BY product_code ORDER BY product_code').fetchall()
    print('\n需求覆盖矩阵（产品 / 可建单 / 待固定方案）')
    bad = []
    for r in rows:
        print('  %-4s %4d %4d' % (r['product_code'] or '—', r['ready'], r['blocked']))
        if r['ready'] <= 0:
            bad.append('产品 %s 没有“未进版本且测试方案已固定”的需求' % (r['product_code'] or '—'))

    dst = tcon.execute('SELECT status, COUNT(*) n FROM qt_defects GROUP BY status').fetchall()
    print('\n缺陷状态覆盖（状态 / 条数）')
    seen = {}
    for r in dst:
        seen[r['status']] = int(r['n'])
        print('  %-6s %4d' % (r['status'], r['n']))
    for need in ('待修复', '修复中', '已解决', '挂起', '已关闭'):
        if not seen.get(need):
            bad.append('缺陷状态 %s 没有样本' % need)

    if bad:
        print('\n覆盖不足：')
        for x in bad:
            print('  - ' + x)
        return 1
    print('\n覆盖矩阵完整。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
