# -*- coding: utf-8 -*-
"""v17.8.15.0 全系统演示数据：在 rich 种子上补齐客户、共享表、测试点、反馈、
WBS 进行中任务和真实时间分布，覆盖平台全部业务页面。

用法：
    python scripts/seed_demo_full_v17815.py <环境根目录>
"""
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import seed_demo_rich as R
import seed_demo_v17810 as S

ROOT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else '.')
S.ROOT = ROOT
TODAY = datetime(2026, 12, 8)


def con(name):
    c = sqlite3.connect(os.path.join(ROOT, name))
    c.row_factory = sqlite3.Row
    return c


def dt(day, hour=9, minute=0):
    return day.strftime('%Y-%m-%d %H:%M:%S')[:-8] + '%02d:%02d:00' % (hour, minute)


def points():
    """给每条需求补两个测试点，并把已有用例挂到测试点上。"""
    t = con('data/quality_testing.db')
    reqs = t.execute("SELECT id, campaign_id, code, title, acceptance FROM qt_requirements "
                     "WHERE deleted_at IS NULL ORDER BY id").fetchall()
    made = 0
    for req in reqs:
        existing = t.execute("SELECT id FROM qt_points WHERE requirement_id=? AND deleted_at IS NULL "
                             "ORDER BY id LIMIT 2", (req['id'],)).fetchall()
        ids = [int(x['id']) for x in existing]
        for k, label in enumerate(('主流程验证', '异常与边界'), 1):
            if len(ids) >= k:
                continue
            title = '%s · %s' % (req['title'], label)
            code = 'TP-%s-%02d' % (req['code'], k)
            pid = S.insert(t, 'qt_points', {
                'campaign_id': req['campaign_id'] or 0, 'code': code, 'requirement_id': req['id'],
                'title': title,
                'design_method': '场景法 / 等价类' if k == 1 else '边界值 / 故障注入',
                'expected': (req['acceptance'] or '符合需求验收标准').split('\n')[0],
                'deleted_at': None, 'deleted_by': '',
                'created_at': dt(TODAY - timedelta(days=20 - req['id'] % 12), 10, 15 + k),
                'updated_at': dt(TODAY - timedelta(days=20 - req['id'] % 12), 10, 15 + k),
            })
            ids.append(pid)
            made += 1
        cases = t.execute("SELECT id FROM qt_cases WHERE requirement_id=? AND deleted_at IS NULL "
                          "ORDER BY id", (req['id'],)).fetchall()
        for i, row in enumerate(cases):
            t.execute('UPDATE qt_cases SET point_id=? WHERE id=?', (ids[i % len(ids)], row['id']))
    t.commit(); t.close()
    return made


def customers():
    """客户与在用/在升版本台账。"""
    v = con('data/version_plan.db')
    v.execute('DELETE FROM version_plan_customer_products')
    v.execute('DELETE FROM version_plan_customers')
    rows = [
        # 名称, 产品, 当前版本, 在升版本, 定制分支, 合入目标, 合并截止, 联系人, 备注
        ('重庆城投水务', 'NB2', '3.5.0', '3.6.0', 'NB2-CQSW-2026', '3.7.0', '2026-12-25',
         '李工 / 023-6388 1200', '水务远传项目，现场 2.1 万台，要求 12 月底完成灰度'),
        ('南方电网', 'NB2', '3.5.0', '3.6.0', 'NB2-CSG-2026', '3.7.0', '2026-12-20',
         '陈工 / 020-3812 6600', '电力专网，覆盖广东、广西、云南三省，需并行验证 GW2'),
        ('江苏移动', 'NB3', '5.0.0', '5.1.0', 'NB3-JSMC-2026', '5.2.0', '2027-01-15',
         '周经理 / 025-8321 9000', 'RedCap 试点，重点验证弱网重连与低功耗'),
        ('浙江利尔达', 'GW2', '4.1.0', '4.2.0', 'GW2-LIERDA-2026', '4.3.0', '2027-01-08',
         '王工 / 0571-8820 3300', 'OEM 客户，网关双 WAN 与缓存补传为验收重点'),
        ('长安汽车', 'CM5', '1.9.0', '2.0.0', 'CM5-CA-2026', '2.1.0', '2027-01-20',
         '赵工 / 023-6759 1000', '车规项目，A/B 分区与安全启动必须通过整车厂验收'),
        ('合肥蔚来', 'CM6', '2.9.0', '3.0.0', 'CM6-NIO-2026', '3.1.0', '2027-02-05',
         '刘工 / 0551-6288 5500', '出口车型项目，需满足欧盟 eCall 与低温冷启动'),
        ('国家电网重庆', 'AE1', '0.9.0', '1.0.0', 'AE1-SGCC-CQ-2026', '1.1.0', '2027-01-16',
         '何工 / 023-6366 8800', '路侧终端试点 36 个路口，重点 V2X 时延与离线自治'),
        ('深圳水务集团', 'NB2', '3.4.0', '3.5.0', 'NB2-SZSW-2026', '3.6.0', '2026-12-30',
         '黄工 / 0755-8213 7700', '存量客户，关注 OTA 回滚与异常掉电恢复'),
        ('成都轨道交通', 'GW3', '6.0.0', '6.1.0', 'GW3-CDGD-2026', '6.2.0', '2027-02-12',
         '杨工 / 028-8612 2200', '车载网关项目，需完成双 WAN 切换与日志回传'),
        ('内部平台用户', 'PLT', '2.4.0', '3.0.0', 'PLT-INTERNAL-2026', '3.1.0', '2027-01-31',
         '运营管理部 / 内线 6600', '内部业务系统，按部门分批灰度'),
    ]
    for i, r in enumerate(rows):
        cid = S.insert(v, 'version_plan_customers', {
            'name': r[0], 'current_version_no': r[2], 'integrating_version_no': r[3],
            'custom_branch_no': r[4], 'merge_target_no': r[5], 'merge_deadline': r[6],
            'contact': r[7], 'note': r[8], 'product_code': r[1],
            'created_at': dt(TODAY - timedelta(days=90 - i * 5), 9, 30),
            'updated_at': dt(TODAY - timedelta(days=45 - i * 3), 16, 20),
        })
        S.insert(v, 'version_plan_customer_products', {
            'customer_id': cid, 'product_code': r[1],
            'in_use_version': r[2], 'upgrading_version': r[3],
        })
    # 南方电网同时使用 GW2
    cid = v.execute("SELECT id FROM version_plan_customers WHERE name='南方电网'").fetchone()[0]
    S.insert(v, 'version_plan_customer_products', {
        'customer_id': cid, 'product_code': 'GW2', 'in_use_version': '4.1.0', 'upgrading_version': '4.2.0',
    })
    v.commit(); v.close()
    return len(rows) + 1


def _sheet_state(title, rows, cols):
    cell = {}
    all_rows = rows
    for r, row in enumerate(all_rows):
        for c, value in enumerate(row):
            if value is None:
                continue
            cell.setdefault(str(r), {})[str(c)] = {'v': str(value)}
    return json.dumps({
        'id': 'demo-sheet', 'name': title,
        'sheetOrder': ['sheet-1'],
        'sheets': {'sheet-1': {
            'id': 'sheet-1', 'name': title,
            'rowCount': max(30, len(all_rows) + 6),
            'columnCount': max(8, cols),
            'cellData': cell,
        }},
        'styles': {}, 'resources': [],
    }, ensure_ascii=False)


def shared_sheets():
    b = con('business.db')
    b.execute('DELETE FROM univer_rooms')
    rooms = [
        ('客户版本交付跟踪表', '各客户在用版本、在升版本与合并截止日', 'wang.qa', 1, [
            ['客户', '产品', '在用版本', '在升版本', '合并截止', '接口人', '当前状态'],
            ['重庆城投水务', 'NB2', '3.5.0', '3.6.0', '2026-12-25', '李工', '灰度验证中'],
            ['南方电网', 'NB2', '3.5.0', '3.6.0', '2026-12-20', '陈工', '待现场验证'],
            ['江苏移动', 'NB3', '5.0.0', '5.1.0', '2027-01-15', '周经理', '试点准备'],
            ['浙江利尔达', 'GW2', '4.1.0', '4.2.0', '2027-01-08', '王工', '联合调试'],
            ['长安汽车', 'CM5', '1.9.0', '2.0.0', '2027-01-20', '赵工', '整车验收'],
            ['合肥蔚来', 'CM6', '2.9.0', '3.0.0', '2027-02-05', '刘工', '样机验证'],
        ]),
        ('十二月版本发布检查清单', '发布评审前置检查项与责任人', 'zhou.plan', 2, [
            ['检查项', '责任角色', '截止日', '状态', '证据'],
            ['版本范围冻结并归档', '周计划', '2026-12-10', '已完成', 'VP-2026-12-08'],
            ['需求人确认全部通过', '张产品', '2026-12-12', '进行中', '需求工单确认页'],
            ['WBS 交付任务闭环', '李研发', '2026-12-12', '进行中', 'WBS 版本交付'],
            ['部门测试批次完成', '王测试', '2026-12-15', '进行中', 'DT 批次台账'],
            ['发布说明与回滚方案', '张产品', '2026-12-16', '未开始', '版本详情'],
            ['客户升级窗口确认', '周计划', '2026-12-18', '未开始', '客户交付表'],
        ]),
        ('测试环境与样机台账', '内场/外场环境、样机编号与占用情况', 'wang.qa', 3, [
            ['环境', '产品', '样机/设备编号', '固件版本', '占用状态', '保管人', '备注'],
            ['内场-射频实验室', 'NB2', 'NB2-EVB-031', '3.6.0', '占用', '王测试', '弱网重连专项'],
            ['内场-车载实验室', 'CM6', 'CM6-EVB-008', '3.0.0', '占用', '李研发', '低温冷启动'],
            ['外场-重庆城投', 'NB2', 'NB2-FLD-014', '3.5.0', '空闲', '周计划', '现场灰度'],
            ['外场-南方电网', 'GW2', 'GW2-FLD-006', '4.1.0', '占用', '王测试', '双 WAN 切换'],
            ['内场-协议栈', 'PLT', 'PLT-VM-03', '3.0.0', '空闲', '李研发', '流程回归'],
            ['路侧试点', 'AE1', 'AE1-RSU-012', '0.9.0', '占用', '李研发', '36 号路口'],
        ]),
        ('跨部门接口人清单', '需求、研发、测试、计划、交付接口人', 'admin', 4, [
            ['部门', '接口人', '账号', '职责', '备份接口人'],
            ['产品部', '张产品', 'zhang.pm', '需求评审、版本范围', '陈产品'],
            ['研发一部', '李研发', 'li.dev', '实现方案、自测、缺陷修复', '吴研发'],
            ['质量部', '王测试', 'wang.qa', '转测接测、用例执行、报告', '赵测试'],
            ['计划部', '周计划', 'zhou.plan', '版本排期、发布评审', '孙计划'],
            ['交付部', '郑交付', 'zheng.delivery', '客户升级、现场支持', '钱交付'],
        ]),
        ('十二月质量周报数据', '按周统计任务、执行率、缺陷与风险', 'wang.qa', 5, [
            ['周次', '新增任务', '执行用例', '通过率', '新增缺陷', '关闭缺陷', '风险'],
            ['第 49 周', '3', '126', '91.3%', '9', '6', 'NB2 弱网重连不稳定'],
            ['第 50 周', '4', '188', '93.6%', '12', '9', 'CM6 低温启动偶发失败'],
            ['第 51 周', '2', '204', '95.1%', '7', '11', 'AE1 现场供电波动'],
            ['第 52 周', '1', '96', '94.8%', '3', '5', '待发布评审版本集中'],
        ]),
    ]
    for i, (name, desc, owner, version, rows) in enumerate(rooms):
        S.insert(b, 'univer_rooms', {
            'name': name, 'description': desc, 'created_by': owner,
            'created_at': dt(TODAY - timedelta(days=35 - i * 5), 10, 10),
            'updated_at': dt(TODAY - timedelta(days=5 - i), 17, 30),
            'updated_by': owner, 'version': version,
            'state': _sheet_state(name, rows, len(rows[0])),
            'deleted': 0, 'deleted_at': None, 'deleted_by': '',
        })
    b.commit(); b.close()
    return len(rooms)


def wbs_active_tasks():
    """给进行中的 WBS 项目补版本级交付任务，避免 72 条里 69 条已完成。"""
    b = con('business.db')
    projects = b.execute("SELECT id, name, product_code, version_no, owner FROM wbs_projects "
                         "WHERE status='进行中' ORDER BY id").fetchall()
    made = 0
    for p in projects:
        count = b.execute('SELECT COUNT(*) FROM wbs_tasks WHERE project_id=?', (p['id'],)).fetchone()[0]
        tasks = [
            ('版本交付 · 客户验证包与发布说明', '进行中', 55, 'li.dev', 'zhang.pm',
             TODAY - timedelta(days=6), TODAY + timedelta(days=8), '客户验证包、升级说明、回滚脚本'),
            ('版本交付 · 发布评审材料准备', '未开始', 0, 'zhou.plan', 'wang.qa',
             TODAY + timedelta(days=10), TODAY + timedelta(days=20), '发布评审单、风险清单、验收记录'),
        ]
        for i, (name, status, progress, owner, collab, start, end, deliverable) in enumerate(tasks, 1):
            S.insert(b, 'wbs_tasks', {
                'project_id': p['id'], 'wbs_code': str(count + i), 'parent_id': 0,
                'name': name, 'work_content': '按版本交付要求准备客户验证包与评审材料，闭环现场问题。',
                'owner': owner, 'collaborators': collab,
                'plan_start': start.strftime('%Y-%m-%d'), 'plan_end': end.strftime('%Y-%m-%d'),
                'deliverable': deliverable, 'status': status, 'progress': progress,
                'sort_order': count + i, 'priority': 'P2中', 'attachment_path': '',
                'participants': '%s,%s' % (owner, collab), 'notes': '',
                'approval_status': '已通过', 'remark': '演示数据：版本级交付任务',
                'version_no': p['version_no'] or '', 'version_product': p['product_code'] or '',
                'task_type': '版本交付', 'demand_no': '', 'version_mode': 'version',
            })
            made += 1
    b.commit(); b.close()
    return made


def wbs_child_tasks():
    """给 NB3 5.1.0 补一组父子任务，让演示库能直接看出父任务汇总口径。

    原来 92 条任务全是叶子，父任务汇总逻辑在演示数据里没有样本；
    这里只给一个项目补 1.1/1.2 和 6.1/6.2，不动其它项目。
    """
    b = con('business.db')
    p = b.execute("SELECT id, product_code, version_no, owner FROM wbs_projects "
                  "WHERE name LIKE 'NB3 5.1.0%' LIMIT 1").fetchone()
    if not p:
        b.close()
        return 0
    made = 0
    plan = [
        ('1', '1.1', '断点续传主流程', '已完成', 100, 'li.dev', 'zhang.pm',
         '断点续传主流程联调与自测', '断点续传用例、自测记录'),
        ('1', '1.2', '回滚异常场景', '已完成', 100, 'li.dev', 'zhang.pm',
         '回滚异常场景联调与自测', '回滚脚本、异常场景记录'),
        ('6', '6.1', '客户验证包制作', '进行中', 55, 'li.dev', 'zhang.pm',
         '整理客户验证包、升级说明与回滚脚本', '客户验证包 V1'),
        ('6', '6.2', '升级回滚脚本验证', '未开始', 0, 'li.dev', 'wang.qa',
         '在客户环境验证升级与回滚脚本', '升级回滚验证记录'),
    ]
    for pcode, ccode, name, status, progress, owner, collab, work, deliverable in plan:
        parent = b.execute("SELECT id, version_no, version_product FROM wbs_tasks "
                           "WHERE project_id=? AND wbs_code=?", (p['id'], pcode)).fetchone()
        if not parent:
            continue
        exists = b.execute("SELECT id FROM wbs_tasks WHERE project_id=? AND wbs_code=?",
                           (p['id'], ccode)).fetchone()
        if exists:
            continue
        S.insert(b, 'wbs_tasks', {
            'project_id': p['id'], 'wbs_code': ccode, 'parent_id': parent['id'],
            'name': name, 'work_content': work, 'owner': owner, 'collaborators': collab,
            'plan_start': (TODAY - timedelta(days=12)).strftime('%Y-%m-%d'),
            'plan_end': (TODAY + timedelta(days=14)).strftime('%Y-%m-%d'),
            'deliverable': deliverable, 'status': status, 'progress': progress,
            'sort_order': int(ccode.split('.')[1]), 'priority': 'P1高', 'attachment_path': '',
            'participants': '%s,%s' % (owner, collab), 'notes': '',
            'approval_status': '已通过', 'remark': '演示数据：父任务汇总样本',
            'version_no': parent['version_no'] or '', 'version_product': parent['version_product'] or '',
            'task_type': '需求交付', 'demand_no': '', 'version_mode': 'version',
        })
        made += 1
    # 6.1=55、6.2=0，父任务按均值应为 28，种子里先写成一致状态
    b.execute("UPDATE wbs_tasks SET status='进行中', progress=28 WHERE project_id=? AND wbs_code='6'", (p['id'],))
    b.commit(); b.close()
    return made


def normalize_wbs_codes():
    """把演示库的 WBS 编号按父子树重排成连续编号。

    历史演示数据把根任务写成 1.1、1.2…，页面会按编号推断层级，
    根任务被当成子任务缩进，序号也会出现 1.3–1.5 这类空洞。
    这里统一改成根 1、2、3 / 子 1.1、1.2，避免把错误形态带进安装包。
    """
    b = con('business.db')
    rows = b.execute("SELECT id, project_id, parent_id, wbs_code FROM wbs_tasks").fetchall()
    total = 0
    for pid in sorted({r['project_id'] for r in rows}):
        items = [r for r in rows if r['project_id'] == pid]
        kids = {}
        for r in items:
            kids.setdefault(r['parent_id'] or 0, []).append(r)

        def key(r):
            return [int(x) if x.isdigit() else x for x in re.split(r'(\d+)', r['wbs_code'] or '')]

        mapping = {}
        seen = set()

        def walk(parent_id, prefix, depth=0):
            if depth > 20 or parent_id in seen:
                return
            seen.add(parent_id)
            for i, r in enumerate(sorted(kids.get(parent_id, []), key=lambda x: (key(x), x['id'])), 1):
                code = '%s.%d' % (prefix, i) if prefix else str(i)
                mapping[r['id']] = code
                walk(r['id'], code, depth + 1)

        walk(0, '')
        old = {r['id']: (r['wbs_code'] or '').strip() for r in items}
        changed = [(rid, code) for rid, code in mapping.items() if old.get(rid, '') != code]
        if not changed:
            continue
        for i, (rid, _) in enumerate(changed):
            b.execute('UPDATE wbs_tasks SET wbs_code=? WHERE id=?', ('__seed_tmp_%d_%d' % (i, rid), rid))
        for rid, code in changed:
            b.execute('UPDATE wbs_tasks SET wbs_code=? WHERE id=?', (code, rid))
        total += len(changed)
    b.commit(); b.close()
    return total


def review_and_feedback():
    t = con('data/quality_testing.db')
    t.execute('DELETE FROM qt_case_reviewers')
    t.execute('DELETE FROM qt_case_review_logs')
    cases = t.execute("SELECT id, campaign_id, title, created_at FROM qt_cases "
                      "WHERE campaign_id>0 AND deleted_at IS NULL ORDER BY id LIMIT 30").fetchall()
    for i, c in enumerate(cases):
        pending = i % 3 == 0
        S.insert(t, 'qt_case_review_logs', {
            'case_id': c['id'], 'action': 'submit', 'operator': '王测试',
            'remark': '提交用例会签，请确认场景覆盖与预期结果', 'created_at': c['created_at'],
        })
        for reviewer in ('张产品', '王测试' if i % 2 else '周计划'):
            decision = 'pending' if (pending and reviewer == '张产品') else 'approved'
            S.insert(t, 'qt_case_reviewers', {
                'case_id': c['id'], 'reviewer': reviewer, 'decision': decision,
                'remark': '' if decision == 'pending' else '场景覆盖完整，同意定稿',
                'reviewed_at': None if decision == 'pending' else c['created_at'],
                'created_at': c['created_at'],
            })
            if decision == 'approved':
                S.insert(t, 'qt_case_review_logs', {
                    'case_id': c['id'], 'action': 'approve', 'operator': reviewer,
                    'remark': '场景覆盖完整，同意定稿', 'created_at': c['created_at'],
                })
        t.execute('UPDATE qt_cases SET review_status=? WHERE id=?',
                  ('reviewing' if pending else 'approved', c['id']))
    t.execute('DELETE FROM qt_feedbacks')
    feeds = [
        ('使用问题', '新建测试任务时版本下拉能带出需求，但提交后确认状态一直停在待研发确认，不知道下一步该找谁。',
         '/quality_testing/tasks/new', 'wang.qa', '已处理', '转测单提交后由产品负责人做三方向确认，确认后自动流转到测试接测。'),
        ('优化建议', '测试任务列表里未开始的任务也显示 0.0%，容易被理解成执行了但全部失败。',
         '/quality_testing/tasks', 'zhang.pm', '待处理', ''),
        ('使用问题', '版本详情里的部门测试批次显示 0/1 完成，但任务页已经在执行了，口径看不懂。',
         '/version_plan/versions', 'zhou.plan', '待处理', ''),
        ('优化建议', '希望缺陷列表能直接看到需求编号和用例编号，排查时不用来回跳。',
         '/quality_testing/defects', 'li.dev', '已处理', '已在缺陷列增加需求/用例列，并支持按编号搜索。'),
        ('其他', '共享信息列表里希望预置客户交付跟踪表，周会直接看。',
         '/univer/', 'wang.qa', '已处理', '已增加客户版本交付跟踪表与十二月质量周报数据。'),
        ('使用问题', 'WBS 项目里所有任务都显示已完成，看不出哪些版本还在推进。',
         '/wbs/', 'zhou.plan', '已处理', '已补充版本级交付任务，进行中项目会显示客户验证与评审准备。'),
        ('优化建议', '工作台待办只有需求测试方案，没有转测确认和接测提醒。',
         '/', 'wang.qa', '已处理', '工作台已增加转测单研发确认、测试接测和待修复缺陷待办。'),
        ('其他', '白皮书里的端口和部署方式和现在平台不一致，新同事看了会混淆。',
         '/quality_testing/whitepaper', 'li.dev', '待处理', ''),
    ]
    page_campaign = {'/quality_testing/tasks/new': 12, '/quality_testing/tasks': 4,
                     '/version_plan/versions': 4, '/quality_testing/defects': 12}
    feedback_campaign = {}
    for cid in set(page_campaign.values()):
        r = t.execute('SELECT id FROM qt_rounds WHERE campaign_id=? ORDER BY id DESC LIMIT 1', (cid,)).fetchone()
        feedback_campaign[cid] = (cid, (r['id'] if r else 0))
    for i, (cat, content, page, user, status, reply) in enumerate(feeds):
        created = TODAY - timedelta(days=18 - i * 2)
        cid, rid = feedback_campaign.get(page_campaign.get(page), (0, 0))
        S.insert(t, 'qt_feedbacks', {
            'campaign_id': cid, 'round_id': rid, 'category': cat, 'content': content,
            'page_path': page, 'contact': '', 'status': status,
            'reply': reply, 'created_by': user, 'replied_by': 'admin' if reply else '',
            'replied_at': dt(created + timedelta(days=1), 15, 20) if reply else None,
            'created_at': dt(created, 10, 10 + i), 'updated_at': dt(created + timedelta(days=1), 15, 20),
        })
    t.commit(); t.close()


def spread_times():
    """把任务、迭代、需求、用例、缺陷、执行、附件的创建时间摊到真实周期里。"""
    t = con('data/quality_testing.db')
    camps = t.execute('SELECT id, status, created_at FROM qt_campaigns ORDER BY id').fetchall()
    for c in camps:
        r = t.execute('SELECT start_date, end_date, status FROM qt_rounds WHERE campaign_id=? '
                      'ORDER BY id LIMIT 1', (c['id'],)).fetchone()
        try:
            start = datetime.strptime((r['start_date'] or '2026-11-20')[:10], '%Y-%m-%d')
        except Exception:
            start = datetime(2026, 11, 20)
        cstart = min(start - timedelta(days=8 + c['id'] % 4), TODAY - timedelta(days=2))
        cupdated = min(start + timedelta(days=2 + c['id'] % 3), TODAY - timedelta(days=1))
        t.execute('UPDATE qt_campaigns SET created_at=?, updated_at=? WHERE id=?',
                  (dt(cstart, 10, 5 + c['id'] % 10), dt(cupdated, 17, 10), c['id']))
        for rr in t.execute('SELECT id, start_date, end_date, status FROM qt_rounds WHERE campaign_id=?',
                            (c['id'],)).fetchall():
            try:
                rs = datetime.strptime((rr['start_date'] or '2026-11-20')[:10], '%Y-%m-%d')
            except Exception:
                rs = start
            rcreated = min(rs - timedelta(days=3), TODAY - timedelta(days=1))
            t.execute('UPDATE qt_rounds SET created_at=?, updated_at=? WHERE id=?',
                      (dt(rcreated, 9, 30), dt(rcreated, 18, 10), rr['id']))
        for req in t.execute('SELECT id FROM qt_requirements WHERE campaign_id=?', (c['id'],)).fetchall():
            made = min(cstart + timedelta(days=req['id'] % 4), TODAY - timedelta(days=1))
            t.execute('UPDATE qt_requirements SET created_at=?, updated_at=? WHERE id=?',
                      (dt(made, 10, 20 + req['id'] % 30), dt(made + timedelta(days=1), 14, 30), req['id']))
        for case in t.execute('SELECT id FROM qt_cases WHERE campaign_id=?', (c['id'],)).fetchall():
            made = min(cstart + timedelta(days=2 + case['id'] % 7), TODAY - timedelta(days=1))
            t.execute('UPDATE qt_cases SET created_at=?, updated_at=? WHERE id=?',
                      (dt(made, 14, 5 + case['id'] % 50), dt(made + timedelta(days=1), 11, 40), case['id']))
    # 公共用例库：更早的资产维护时间
    for case in t.execute('SELECT id FROM qt_cases WHERE campaign_id=0').fetchall():
        made = datetime(2026, 10, 8) + timedelta(days=case['id'] % 40)
        t.execute('UPDATE qt_cases SET created_at=?, updated_at=? WHERE id=?',
                  (dt(made, 10, case['id'] % 50), dt(made + timedelta(days=2), 16, 20), case['id']))
    for d in t.execute('SELECT id, round_id, bug_no FROM qt_defects').fetchall():
        rr = t.execute('SELECT start_date, end_date FROM qt_rounds WHERE id=?', (d['round_id'],)).fetchone()
        try:
            start = datetime.strptime((rr['start_date'] or '2026-11-20')[:10], '%Y-%m-%d')
        except Exception:
            start = datetime(2026, 11, 20)
        made = min(start + timedelta(days=d['id'] % 8), TODAY - timedelta(days=1))
        new_no = 'BUG-%s-%03d' % (made.strftime('%Y-%m%d'), d['id'])
        t.execute('UPDATE qt_defects SET created_at=?, updated_at=?, verified_at=?, bug_no=?, '
                  'verified_by=CASE WHEN status IN ("已关闭","待验证") THEN "王测试" ELSE "" END '
                  'WHERE id=?',
                  (dt(made, 11, 5 + d['id'] % 50), dt(min(made + timedelta(days=2), TODAY), 17, 10),
                   dt(min(made + timedelta(days=1), TODAY), 15, 30), new_no, d['id']))
        if d['bug_no'] and d['bug_no'] != new_no:
            t.execute('UPDATE qt_executions SET bug_no=? WHERE bug_no=?', (new_no, d['bug_no']))
    for e in t.execute('SELECT id, round_id, exec_date FROM qt_executions').fetchall():
        rr = t.execute('SELECT start_date, end_date FROM qt_rounds WHERE id=?', (e['round_id'],)).fetchone()
        try:
            start = datetime.strptime((rr['start_date'] or '2026-11-20')[:10], '%Y-%m-%d')
            end = datetime.strptime((rr['end_date'] or '2026-12-08')[:10], '%Y-%m-%d')
        except Exception:
            start, end = datetime(2026, 11, 20), datetime(2026, 12, 8)
        made = min(start + timedelta(days=e['id'] % max((end - start).days, 1)), TODAY - timedelta(days=1))
        t.execute('UPDATE qt_executions SET exec_date=?, updated_at=? WHERE id=?',
                  (dt(made, 14, 10 + e['id'] % 45), dt(made, 14, 10 + e['id'] % 45), e['id']))
    for b in t.execute('SELECT id, round_id FROM qt_transfer_bundles').fetchall():
        rr = t.execute('SELECT start_date FROM qt_rounds WHERE id=?', (b['round_id'],)).fetchone()
        try:
            start = datetime.strptime((rr['start_date'] or '2026-11-20')[:10], '%Y-%m-%d')
        except Exception:
            start = datetime(2026, 11, 20)
        t.execute('UPDATE qt_transfer_bundles SET created_at=? WHERE id=?',
                  (dt(start - timedelta(days=4), 16, 20), b['id']))
        t.execute('UPDATE qt_artifacts SET uploaded_at=? WHERE bundle_id=?',
                  (dt(start - timedelta(days=3), 9, 40), b['id']))
    # 已接收/已完成任务的接测与研发确认时间跟随迭代
    for tr in t.execute('SELECT id, round_id, confirm_status FROM qt_transfers').fetchall():
        rr = t.execute('SELECT start_date FROM qt_rounds WHERE id=?', (tr['round_id'],)).fetchone()
        try:
            start = datetime.strptime((rr['start_date'] or '2026-11-20')[:10], '%Y-%m-%d')
        except Exception:
            start = datetime(2026, 11, 20)
        if tr['confirm_status'] in ('待测试接收', '已接收', '已完成'):
            t.execute('UPDATE qt_transfers SET dev_confirm_at=? WHERE id=?',
                      (dt(start - timedelta(days=5), 15, 30), tr['id']))
        if tr['confirm_status'] in ('已接收', '已完成'):
            t.execute('UPDATE qt_transfers SET test_accept_at=? WHERE id=?',
                      (dt(start - timedelta(days=2), 9, 20), tr['id']))
    t.commit(); t.close()


def batch_status():
    t = con('data/quality_testing.db')
    t.execute("UPDATE dt_batches SET status='待测试' "
              "WHERE confirm_status IN ('待研发确认','待测试接收')")
    t.commit(); t.close()


def product_owner_accounts():
    """补齐版本规划里引用的产品负责人账号，避免待办无人可接。"""
    b = con('business.db')
    admin = b.execute("SELECT password FROM users WHERE username='admin'").fetchone()
    if not admin:
        b.close()
        return 0
    added = 0
    # 三方向独立确认至少需要三个不同的研发账号；演示数据补齐吴研发、赵研发。
    for username, display in [('chen.pm', '陈产品'), ('li.pm', '李产品'), ('zhou.pm', '周产品'),
                              ('wu.dev', '吴研发'), ('zhao.dev', '赵研发')]:
        if b.execute('SELECT 1 FROM users WHERE username=?', (username,)).fetchone():
            continue
        b.execute('INSERT INTO users(username,password,display_name,role,is_active,created_at,deleted,department) '
                  'VALUES(?,?,?,?,?,?,0,?)',
                  (username, admin['password'], display, 'user', 1, dt(TODAY, 9, 30),
                   '研发一部' if username.endswith('.dev') else '产品部'))
        added += 1
    b.commit(); b.close()
    return added


def sync_version_statuses():
    """版本状态必须跟随当前测试轮次，不能出现“研发未确认但版本已待发布评审”。"""
    t = con('data/quality_testing.db')
    v = con('data/version_plan.db')
    fixed = 0
    for c in t.execute("SELECT c.product_code, c.target_version, r.status FROM qt_campaigns c "
                       "JOIN qt_rounds r ON r.campaign_id=c.id WHERE c.status='active'").fetchall():
        row = v.execute('SELECT status FROM version_plan_versions WHERE product_code=? AND version_no=?',
                        (c['product_code'], c['target_version'])).fetchone()
        if not row:
            continue
        cur = (row['status'] or '').strip()
        if cur == '已发布':
            continue
        if c['status'] in ('待研发确认', '待测试接收'):
            target = '开发中'
        elif c['status'] == '测试中':
            target = '测试中'
        elif c['status'] == '已完成':
            target = '待发布评审'
        else:
            continue
        if cur != target:
            v.execute('UPDATE version_plan_versions SET status=?, updated_at=? WHERE product_code=? AND version_no=?',
                      (target, dt(TODAY - timedelta(days=1), 18, 0), c['product_code'], c['target_version']))
            fixed += 1
    v.commit(); t.close(); v.close()
    return fixed


def sync_transfer_owners():
    """转测单的研发/产品负责人必须等于该产品线的真实负责人，否则待办会派错人。"""
    t = con('data/quality_testing.db')
    v = con('data/version_plan.db')
    b = con('business.db')
    fixed = 0
    owners = {r['code']: r['owner'] for r in v.execute('SELECT code,owner FROM version_plan_products').fetchall()}
    names = {r['username']: (r['display_name'] or r['username']) for r in b.execute('SELECT username,display_name FROM users').fetchall()}
    for tr in t.execute('SELECT t.id,t.product_manager,c.product_code,c.owner FROM qt_transfers t '
                        'JOIN qt_rounds r ON r.id=t.round_id JOIN qt_campaigns c ON c.id=r.campaign_id').fetchall():
        owner = owners.get(tr['product_code'] or '') or tr['product_manager']
        want = names.get(owner, owner)
        if (tr['product_manager'] or '') != want:
            t.execute('UPDATE qt_transfers SET product_manager=? WHERE id=?', (want, tr['id']))
            fixed += 1
    t.commit(); t.close(); v.close(); b.close()
    return fixed



def sync_demand_lifecycles():
    """需求生命周期必须与版本阶段一致：登记早于冻结，验收不早于测试，发布时间落在版本发布日前。"""
    v = con('data/version_plan.db')
    d = con('data/demand_order.db')
    versions = {(r['version_no'], r['product_code']): dict(r)
                for r in v.execute("SELECT version_no,product_code,status,freeze_date,test_date,release_date "
                                   "FROM version_plan_versions").fetchall()}
    fixed = 0
    for r in d.execute("SELECT id,no,status,version_no,product_code,raised_at,complete_date,expected_date "
                       "FROM demand_order_orders WHERE COALESCE(version_no,'')!=''").fetchall():
        info = versions.get((r['version_no'], r['product_code']))
        if not info:
            continue
        try:
            raised = datetime.strptime(str(r['raised_at'])[:10], '%Y-%m-%d') if r['raised_at'] else None
            freeze = datetime.strptime(str(info['freeze_date'])[:10], '%Y-%m-%d') if info['freeze_date'] else None
            release = datetime.strptime(str(info['release_date'])[:10], '%Y-%m-%d') if info['release_date'] else None
        except ValueError:
            continue
        anchor = None
        done = None
        expected = r['expected_date']
        if release and expected and str(expected)[:10] > release.strftime('%Y-%m-%d'):
            expected = release.strftime('%Y-%m-%d')
        if info['status'] in ('已发布', '已归档') and release:
            anchor = release - timedelta(days=82 + int(r['id']) % 7)
            done = (release - timedelta(days=3)).strftime('%Y-%m-%d')
            expected = release.strftime('%Y-%m-%d')
        elif freeze and raised and raised > freeze:
            anchor = freeze - timedelta(days=18 + int(r['id']) % 6)
        if anchor:
            reviewed = anchor + timedelta(days=2)
            scheme_day = anchor + timedelta(days=10)
            plan_day = anchor + timedelta(days=22)
            locked = anchor + timedelta(days=25)
            if done is None and info['status'] in ('待发布评审',) and release:
                done = (release - timedelta(days=3)).strftime('%Y-%m-%d')
            if done is None:
                done = r['complete_date'] or ''
            d.execute(
                "UPDATE demand_order_orders SET raised_at=?, created_at=?, reviewed_at=?, scheme_output_date=?, "
                "test_plan_output_date=?, test_plan_locked_at=?, complete_date=?, expected_date=?, updated_at=? "
                "WHERE id=?",
                (dt(anchor, 10, 0), dt(anchor - timedelta(minutes=10), 9, 50), dt(reviewed, 15, 20),
                 scheme_day.strftime('%Y-%m-%d'), plan_day.strftime('%Y-%m-%d'), dt(locked, 16, 0),
                 done, expected, dt((release - timedelta(days=1)) if release and info['status'] in ('已发布','已归档')
                                    else (TODAY - timedelta(days=1)), 18, 0), r['id']))
            fixed += 1
        elif expected != r['expected_date']:
            d.execute('UPDATE demand_order_orders SET expected_date=?, updated_at=? WHERE id=?',
                      (expected, dt(TODAY - timedelta(days=1), 17, 45), r['id']))
        # 版本还在开发/测试时，需求不能提前进入验收通过
        new_status = r['status']
        if info['status'] == '开发中' and new_status in ('待验收确认', '验收通过'):
            new_status = '交付中'
        elif info['status'] == '测试中' and new_status == '验收通过':
            new_status = '待验收确认'
        if new_status != r['status']:
            d.execute('UPDATE demand_order_orders SET status=?, updated_at=? WHERE id=?',
                      (new_status, dt(TODAY - timedelta(days=1), 17, 40), r['id']))
    d.commit(); v.close(); d.close()
    return fixed


def sync_released_batch_dates():
    """已发布版本的测试批次不能晚于发布时间；批次号按实际创建日重写。"""
    v = con('data/version_plan.db')
    t = con('data/quality_testing.db')
    versions = {(r['version_no'], r['product_code']): dict(r)
                for r in v.execute("SELECT version_no,product_code,status,test_date,release_date "
                                   "FROM version_plan_versions").fetchall()}
    fixed = 0
    for b in t.execute("SELECT id,batch_no,version_no,product_code,created_at,status "
                       "FROM dt_batches").fetchall():
        info = versions.get((b['version_no'], b['product_code']))
        if not info or info['status'] not in ('已发布', '已归档') or not info['release_date']:
            continue
        rel = datetime.strptime(str(info['release_date'])[:10], '%Y-%m-%d')
        if str(b['created_at'] or '')[:10] <= rel.strftime('%Y-%m-%d'):
            continue
        try:
            base = datetime.strptime(str(info['test_date'])[:10], '%Y-%m-%d') if info['test_date'] else rel - timedelta(days=22)
        except ValueError:
            base = rel - timedelta(days=22)
        created = min(base - timedelta(days=3), rel - timedelta(days=12))
        completed = rel - timedelta(days=1)
        batch_no = 'BT-%s-%03d' % (created.strftime('%Y-%m%d'), int(b['id']))
        t.execute("UPDATE dt_batches SET batch_no=?, created_at=?, completed_at=?, updated_at=? WHERE id=?",
                  (batch_no, dt(created, 9, 10), dt(completed, 17, 30), dt(completed, 17, 35), b['id']))
        fixed += 1
    t.commit(); v.close(); t.close()
    return fixed


def main():
    R.main()
    added_points = points()
    added_customers = customers()
    added_rooms = shared_sheets()
    added_wbs = wbs_active_tasks()
    fixed_wbs_codes = normalize_wbs_codes()
    added_wbs_children = wbs_child_tasks()
    review_and_feedback()
    added_accounts = product_owner_accounts()
    spread_times()
    fixed_versions = sync_version_statuses()
    fixed_owners = sync_transfer_owners()
    fixed_demands = sync_demand_lifecycles()
    batch_status()
    fixed_batches = sync_released_batch_dates()
    # 复核关键数据量
    b = con('business.db')
    v = con('data/version_plan.db')
    t = con('data/quality_testing.db')
    # 演示数据也要符合真实发起人：测试任务由产品负责人建，测试负责人负责接测/执行。
    for row in v.execute('SELECT code, owner FROM version_plan_products WHERE COALESCE(owner,"")!=""'):
        t.execute('UPDATE qt_campaigns SET created_by=? WHERE product_code=?',
                  (row['owner'], row['code']))
    t.commit()
    counts = {
        'customers': v.execute('SELECT COUNT(*) FROM version_plan_customers').fetchone()[0],
        'shared_sheets': b.execute('SELECT COUNT(*) FROM univer_rooms WHERE deleted=0').fetchone()[0],
        'wbs_tasks': b.execute('SELECT COUNT(*) FROM wbs_tasks').fetchone()[0],
        'wbs_active': b.execute("SELECT COUNT(*) FROM wbs_tasks WHERE status='进行中'").fetchone()[0],
        'points': t.execute('SELECT COUNT(*) FROM qt_points WHERE deleted_at IS NULL').fetchone()[0],
        'feedbacks': t.execute('SELECT COUNT(*) FROM qt_feedbacks').fetchone()[0],
        'case_reviewers': t.execute('SELECT COUNT(*) FROM qt_case_reviewers').fetchone()[0],
        'defects_today': t.execute("SELECT COUNT(*) FROM qt_defects WHERE substr(created_at,1,10)='2026-12-08'").fetchone()[0],
        'cases_distinct_days': t.execute("SELECT COUNT(DISTINCT substr(created_at,1,10)) FROM qt_cases").fetchone()[0],
    }
    print('FULL_OK', json.dumps(counts, ensure_ascii=False),
          'new_points=%d customers=%d rooms=%d wbs=%d accounts=%d versions=%d owners=%d demands=%d batches=%d' % (
              added_points, added_customers, added_rooms, added_wbs, added_accounts, fixed_versions, fixed_owners, fixed_demands, fixed_batches))
    b.close(); v.close(); t.close()


if __name__ == '__main__':
    main()
