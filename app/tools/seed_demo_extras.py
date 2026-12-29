# -*- coding: utf-8 -*-
"""演示包收尾：补 WBS 演示项目 + 把磁盘上不存在的资料标记为缺失（v17.11.4.2）

背景：含演示数据的包此前 WBS 库是空的，打开「WBS计划管理」只能看到“暂无项目”，
演示和回归都覆盖不到 WBS；资料中心部分索引指向的实体文件没随包带出去，
点下载直接 404，看起来像系统坏了。

本脚本只写演示库，幂等：
  · 没有 WBS 项目时，建一个 NB3 量产导入项目（7 条任务，含 2 条已完成）；
  · 把 fc_files 里 stored_path 不存在、但仍标 active 的记录改成 missing（不删数据）。

用法：
    python3 app/tools/seed_demo_extras.py --app <含 data/ 与 business.db 的应用目录>
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime

NOW = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

PROJECT = dict(name='NB3 量产导入与交付保障',
               description='NB3 版本量产导入：测试环境搭建、产线验证、交付资料与现场支持。',
               owner='zhang.pm', start_date='2026-10-01', end_date='2026-12-31',
               participants='li.dev,wang.qa,zhou.plan')

TASKS = [
    ('1', '样板与测试环境准备', 'li.dev', '2026-10-01', '2026-10-12', 'setup', 0),
    ('1.1', '样板到位并点亮', 'li.dev', '2026-10-01', '2026-10-08', 'work', 100),
    ('1.2', '测试环境搭建与连通性验证', 'wang.qa', '2026-10-05', '2026-10-12', 'work', 100),
    ('2', '产线小批量试产验证', 'zhang.pm', '2026-10-15', '2026-11-20', 'trial', 0),
    ('2.1', '产测脚本与夹具验证', 'wu.dev', '2026-10-15', '2026-11-05', 'work', 0),
    ('2.2', '小批量良率与稳定性统计', 'wang.qa', '2026-11-01', '2026-11-20', 'work', 0),
    ('3', '交付资料与现场支持', 'zhou.plan', '2026-11-20', '2026-12-31', 'work', 0),
]


def seed_wbs(app_dir):
    db = os.path.join(app_dir, 'business.db')
    if not os.path.exists(db):
        print('WBS: business.db 不存在，跳过')
        return
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    n = con.execute('SELECT COUNT(*) FROM wbs_projects').fetchone()[0]
    if n:
        print(f'WBS: 已有 {n} 个项目，跳过')
        con.close()
        return
    cur = con.execute(
        'INSERT INTO wbs_projects(name,description,owner,start_date,end_date,status,created_at,updated_at,'
        'participants,approver,approval_status,project_type,created_by) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (PROJECT['name'], PROJECT['description'], PROJECT['owner'], PROJECT['start_date'], PROJECT['end_date'],
         '进行中', NOW, NOW, PROJECT['participants'], '', '已通过', '研发项目', ''))
    pid = cur.lastrowid
    ids = {}
    for code, name, owner, a, b, ttype, progress in TASKS:
        parent = ids.get(code.rsplit('.', 1)[0], 0) if '.' in code else 0
        status = '已完成' if progress >= 100 else '未开始'
        cur = con.execute(
            'INSERT INTO wbs_tasks(project_id,wbs_code,parent_id,name,work_content,owner,collaborators,'
            'plan_start,plan_end,deliverable,status,progress,sort_order,priority,participants,'
            'approval_status,remark,version_no,version_product,task_type,demand_no,version_mode,dates_auto) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (pid, code, parent, name, '', owner, '', a, b, '', status, progress, 0, 'P2中', None,
             '已通过', '', '', '', ttype, '', 'none', 0))
        ids[code] = cur.lastrowid
    con.commit()
    con.close()
    print(f'WBS: 已建项目「{PROJECT["name"]}」id={pid}，任务 {len(TASKS)} 条')


def mark_missing_files(app_dir):
    db = os.path.join(app_dir, 'data', 'file_center.db')
    if not os.path.exists(db):
        print('资料: file_center.db 不存在，跳过')
        return
    con = sqlite3.connect(db)
    rows = con.execute("SELECT id, stored_path FROM fc_files WHERE status='active'").fetchall()
    missing = []
    for fid, path in rows:
        if not path:
            missing.append(fid)
        elif not os.path.isfile(os.path.join(app_dir, path)):
            missing.append(fid)
    for fid in missing:
        con.execute("UPDATE fc_files SET status='missing', updated_at=? WHERE id=?", (NOW, fid))
    con.commit()
    con.close()
    print(f'资料: active {len(rows)} 条，标记缺失 {len(missing)} 条')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--app', required=True, help='应用目录（含 business.db 与 data/）')
    args = ap.parse_args()
    app_dir = os.path.abspath(args.app)
    if not os.path.isdir(os.path.join(app_dir, 'data')):
        print('目录不像应用根目录（缺 data/）：', app_dir)
        sys.exit(2)
    seed_wbs(app_dir)
    mark_missing_files(app_dir)


if __name__ == '__main__':
    main()
