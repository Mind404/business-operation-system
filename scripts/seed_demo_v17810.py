# -*- coding: utf-8 -*-
"""v17.8.10.0 全场景演示数据生成器。

用法：
    python scripts/seed_demo_v17810.py <环境根目录>

环境根目录需包含 business.db 与 data/demand_order.db、data/version_plan.db、
data/quality_testing.db。脚本只清空业务域数据，不动用户、插件注册和系统设置。
生成的数据覆盖：4 个产品、11 个版本、66 条需求、8 个 WBS 项目、5 个测试任务、
60 条基础用例、50 条需求用例、5 套基础回归套件、20 条缺陷，并保持需求单号
在需求工单 / 版本规划 / WBS / 部门测试四处一致。
"""
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta

import hashlib

ROOT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else '.')
NOW = '2026-12-08 09:30:00'
TODAY = datetime(2026, 12, 8)


def db(name='business.db'):
    path = os.path.join(ROOT, name)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def q(con, sql, params=()):
    return con.execute(sql, params).fetchall()


def one(con, sql, params=()):
    row = con.execute(sql, params).fetchone()
    return dict(row) if row else None


def run(con, sql, params=()):
    cur = con.execute(sql, params)
    return cur.lastrowid


def insert(con, table, values):
    cols = list(values.keys())
    sql = 'INSERT INTO %s (%s) VALUES (%s)' % (
        table, ','.join(cols), ','.join('?' for _ in cols))
    return run(con, sql, tuple(values[c] for c in cols))


def purge(con, tables):
    for table in tables:
        try:
            con.execute('DELETE FROM %s' % table)
            con.execute('DELETE FROM sqlite_sequence WHERE name=?', (table,))
        except Exception:
            pass


def day(offset):
    return (TODAY + timedelta(days=offset)).strftime('%Y-%m-%d')


def ts(offset, hour=9, minute=0):
    return (TODAY + timedelta(days=offset)).strftime('%Y-%m-%d %H:%M:%S')[:-8] + '%02d:%02d:00' % (hour, minute)


PRODUCTS = [
    ('NB2', '通信模组 NB2', 'zhang.pm', '5G RedCap 低功耗通信模组，年出货 120 万片'),
    ('GW2', '通信模组 GW2', 'zhang.pm', 'Cat.1 工业网关模组，面向能源与制造现场'),
    ('CM5', '车载通信模组 CM5', 'zhang.pm', '车规级蜂窝通信模组，供应重庆与合肥两家主机厂'),
    ('PLT', '业务运转平台', 'admin', '需求、版本、WBS、测试一体化的内部业务系统'),
]

# 版本：(产品, 版本号, 类型, 基础版本, 状态, 冻结日, 测试日, 发布日, 模块, 客户)
VERSIONS = [
    ('NB2', '3.4.0', '迭代', '3.3.0', '已归档', '2026-08-26', '2026-09-02', '2026-09-12', '低功耗,OTA', '重庆城投水务'),
    ('NB2', '3.5.0', '迭代', '3.4.0', '已发布', '2026-10-12', '2026-10-26', '2026-10-30', '低功耗,OTA,射频', '重庆城投水务'),
    ('NB2', '3.6.0', '迭代', '3.5.0', '测试中', '2026-11-24', '2026-12-12', '2026-12-18', 'eDRX,多频段,OTA', '重庆城投水务,南方电网'),
    ('NB2', '3.7.0', '规划', '3.6.0', '规划中', '2027-01-15', '2027-01-22', '2027-01-29', 'GNSS,低功耗', '江苏移动'),
    ('GW2', '4.1.0', '迭代', '4.0.0', '已发布', '2026-09-08', '2026-09-18', '2026-09-25', '网关,双WAN', '南方电网'),
    ('GW2', '4.2.0', '迭代', '4.1.0', '测试中', '2026-11-20', '2026-12-10', '2026-12-20', '双WAN,告警,边缘规则', '南方电网,浙江利尔达'),
    ('GW2', '4.3.0', '迭代', '4.2.0', '已冻结', '2026-12-20', '2026-12-28', '2027-01-08', 'Modbus,缓存补传', '浙江利尔达'),
    ('CM5', '1.9.0', '迭代', '1.8.0', '已发布', '2026-08-14', '2026-08-24', '2026-08-30', '冷启动,CAN', '长安汽车'),
    ('CM5', '2.0.0', '发布', '1.9.0', '待发布评审', '2026-11-18', '2026-12-01', '2026-12-15', '安全启动,A/B分区,诊断', '长安汽车,合肥蔚来'),
    ('CM5', '2.1.0', '规划', '2.0.0', '规划中', '2027-01-20', '2027-01-28', '2027-02-05', '多网络,紧急呼叫', '合肥蔚来'),
    ('PLT', '2.4.0', '迭代', '2.3.0', '开发中', '2026-12-05', '2026-12-23', '2026-12-31', '需求,WBS,测试', '内部'),
    ('PLT', '2.5.0', '规划', '2.4.0', '规划中', '2027-01-18', '2027-01-26', '2027-02-03', '工作台,报表', '内部'),
]

THEMES = {
    'NB2': [
        '异常掉电后业务自动恢复', '多频段小区重选与回退', 'eDRX 深睡唤醒时延优化',
        'OTA 断点续传与失败回滚', '射频频偏温补补偿', '网络拥塞时的退避策略',
        '低功耗待机电流优化', 'GNSS 冷启动快速定位', '空口日志隐私脱敏',
        '双卡切换与业务连续性', '弱信号下的重连风暴抑制', '模组温度分级降频',
        '运营商配置文件自适应', '出厂参数批量校验',
    ],
    'GW2': [
        '双 WAN 链路故障切换', 'OTA 升级失败自动回滚', '设备离线分级告警',
        'Modbus 点位映射与批量下发', '边缘规则引擎离线运行', '4G 信号质量看板',
        '断网期间本地缓存补传', '远程命令审计与二次确认', '硬件看门狗复位策略',
        'NTP 时间同步与漂移校正', 'LAN 口流量限速', '多客户端并发接入',
    ],
    'CM5': [
        '低温冷启动时间优化', 'CAN 唤醒与休眠一致性', '车规温度保护降额',
        '掉电日志完整落盘', '安全启动签名校验', '远程诊断通道加固',
        '地下车库多网络切换', '休眠漏电流优化', 'A/B 分区升级原子性',
        '紧急呼叫链路优先级', 'GNSS 与蜂窝联合定位', '整车电磁干扰复测',
    ],
    'PLT': [
        '需求工单与版本规划联动', '版本全链路总控台', 'WBS 需求自动展开',
        '部门测试精简为五入口', '缺陷跨轮次闭环', '基础用例库与套件',
        '工作台待办聚合', '权限与审计留痕', '版本发布门禁',
        '报表与数据导出', '插件启停与数据备份', '操作日志检索',
    ],
}

SOURCES = ['客户需求', '内部改进', '售后问题', '认证要求', '竞品对标']
CUSTOMERS = ['重庆城投水务', '南方电网', '浙江利尔达', '长安汽车', '合肥蔚来', '江苏移动', '内部']
CONTACTS = ['王工', '李经理', '陈主管', '周工', '赵工']
DEMAND_TYPES = ['新增功能', '优化改进', '缺陷修复', '定制需求']
PRIORITIES = ['紧急', '高', '中', '低']

# 版本需求状态组合（按顺序消费主题）
VERSION_PLAN = [
    ('NB2', '3.4.0', ['已发布'] * 3),
    ('NB2', '3.5.0', ['已发布'] * 4),
    ('NB2', '3.6.0', ['交付中', '交付中', '交付中', '交付中', '待验收确认', '验收通过']),
    ('NB2', '3.7.0', ['方案已定'] * 4),
    ('GW2', '4.1.0', ['已发布'] * 3),
    ('CM5', '1.9.0', ['已发布'] * 3),
    ('GW2', '4.2.0', ['交付中', '交付中', '交付中', '待验收确认', '验收通过']),
    ('GW2', '4.3.0', ['方案已定'] * 3),
    ('CM5', '2.0.0', ['验收通过'] * 4),
    ('CM5', '2.1.0', ['方案已定'] * 3),
    ('PLT', '2.4.0', ['交付中', '交付中', '交付中', '验收通过']),
    ('PLT', '2.5.0', ['方案已定'] * 3),
]

UNPLANNED = [
    ('待评审', 8), ('待方案', 6), ('待测试方案', 5),
    ('方案已定', 4), ('挂起', 2), ('已关闭', 2),
]

TESTING_VERSIONS = [
    # product, version, campaign status, round status, conclusion, confirm_status, executed_ratio
    ('NB2', '3.5.0', 'active', '已完成', '通过', '已完成', 1.0),
    ('NB2', '3.6.0', 'active', '测试中', '', '已接收', 0.70),
    ('GW2', '4.1.0', 'active', '已完成', '通过', '已完成', 1.0),
    ('GW2', '4.2.0', 'active', '测试中', '', '已接收', 0.30),
    ('CM5', '2.0.0', 'active', '已完成', '有条件通过', '已完成', 1.0),
    # 已归档版本也保留完整测试任务，保证“已发布需求”能追溯用例与结论
    ('NB2', '3.4.0', 'archived', '已完成', '通过', '已完成', 1.0),
    ('CM5', '1.9.0', 'archived', '已完成', '通过', '已完成', 1.0),
]


def clear_all():
    d = db('data/demand_order.db')
    purge(d, ['demand_order_orders', 'demand_order_schemes', 'demand_order_transfers',
              'demand_order_steps', 'demand_order_timeline', 'demand_order_attachments'])
    d.commit(); d.close()

    v = db('data/version_plan.db')
    purge(v, ['version_plan_products', 'version_plan_versions', 'version_plan_demands',
              'version_plan_logs', 'version_plan_releases', 'version_plan_release_checks',
              'version_plan_release_signoffs', 'version_plan_pool', 'version_plan_trains',
              'version_plan_items', 'version_plan_load_changes', 'version_plan_assessments',
              'version_plan_checks', 'version_plan_notices', 'version_plan_customer_products',
              'version_plan_releases_rk_mig', 'version_plan_customers'])
    v.commit(); v.close()

    t = db('data/quality_testing.db')
    purge(t, ['qt_campaigns', 'qt_rounds', 'qt_round_fix_defects', 'qt_requirements', 'qt_points', 'qt_cases',
              'qt_case_reviewers', 'qt_case_review_logs', 'qt_iter_reqs', 'qt_iter_cases',
              'qt_iter_exclusions', 'qt_executions', 'qt_exec_attachments', 'qt_transfers',
              'qt_reports', 'qt_defects', 'qt_defect_mutes', 'qt_artifacts', 'qt_feedbacks',
              'qt_release_note_drafts', 'qt_defect_mute_rules', 'qt_campaign_reports',
              'qt_release_notes', 'qt_legacy_map', 'qt_transfer_bundles', 'qt_req_case_links',
              'qt_case_suites', 'qt_case_suite_items', 'qt_transfer_changes', 'dt_batches',
              'dt_items'])
    t.commit(); t.close()

    b = db()
    purge(b, ['wbs_projects', 'wbs_tasks'])
    b.execute('DELETE FROM operation_logs')
    b.commit(); b.close()


def seed_users():
    b = db()
    admin = one(b, 'SELECT * FROM users WHERE username=?', ('admin',))
    for username, name, dept in [
        ('zhang.pm', '张产品', '产品部'), ('li.dev', '李研发', '研发一部'),
        ('wang.qa', '王测试', '质量部'), ('zhou.plan', '周计划', '计划部')]:
        if not one(b, 'SELECT id FROM users WHERE username=?', (username,)):
            insert(b, 'users', {
                'username': username, 'password': admin['password'], 'display_name': name,
                'role': 'user', 'is_active': 1, 'created_at': NOW, 'deleted': 0,
                'department': dept,
            })
    b.commit(); b.close()


def seed_products_versions():
    v = db('data/version_plan.db')
    for code, name, owner, desc in PRODUCTS:
        insert(v, 'version_plan_products', {
            'code': code, 'name': name, 'owner': owner, 'status': '启用',
            'description': desc, 'created_at': NOW, 'updated_at': NOW,
        })
    for i, item in enumerate(VERSIONS):
        product, ver, vt, base, status, freeze, test, release, modules, customers = item
        frozen_at = (freeze + ' 18:00:00') if status not in ('规划中',) else ''
        released_at = (release + ' 17:30:00') if status in ('已发布', '已归档') else ''
        review_status = '已通过' if status in ('已发布', '已归档') else ('待评审' if status == '待发布评审' else '未提交')
        insert(v, 'version_plan_versions', {
            'version_no': ver, 'vtype': vt, 'product_code': product, 'base_version_no': base,
            'freeze_date': freeze, 'test_date': test, 'release_date': release,
            'modules': modules, 'interface_change': '无' if vt == '迭代' else '新增诊断接口',
            'regression_scope': '核心业务回归 + 上一版本已知问题复测',
            'known_issues': '无' if i % 4 else '弱信号下偶发重连，已列入观察',
            'target_customers': customers, 'upgrade_path': '覆盖升级，支持回滚',
            'merge_target_no': '', 'merge_deadline': '', 'status': status,
            'frozen_at': frozen_at, 'frozen_by': '张产品' if frozen_at else '',
            'unfreeze_log': '', 'released_at': released_at, 'created_at': NOW, 'updated_at': NOW,
            'rollback_plan': '回滚到 %s' % base,
            'scope_frozen_at': frozen_at, 'release_review_status': review_status,
            'release_reviewer': '产品经理' if status == '待发布评审' else '',
            'release_review_by': '产品经理' if review_status == '已通过' else '',
            'release_review_at': (release + ' 17:00:00') if review_status == '已通过' else '',
            'release_review_note': '需求、WBS、测试结论三处一致，同意发布' if review_status == '已通过' else '',
            'release_review_submitted_by': '张产品' if status == '待发布评审' else '',
            'release_review_submitted_at': '2026-12-07 16:20:00' if status == '待发布评审' else '',
            'release_review_submit_note': '版本测试完成，提交发布评审' if status == '待发布评审' else '',
        })
        if status in ('已发布', '已归档', '待发布评审'):
            insert(v, 'version_plan_releases', {
                'version_no': ver, 'product_code': product,
                'content': '%s %s 版本发布：%s' % (product, ver, modules),
                'status': '已发布' if status in ('已发布', '已归档') else '待评审',
                'created_at': NOW, 'updated_at': NOW,
                'finalized_by': '张产品' if status in ('已发布', '已归档') else '',
            })
            for n in range(1, 7):
                insert(v, 'version_plan_release_checks', {
                    'version_no': ver, 'product_code': product, 'item_no': str(n),
                    'label': ['需求确认', 'WBS 交付', '测试结论', '回归范围', '发布说明', '回滚方案'][n - 1],
                    'result': '通过', 'evidence': '系统自动汇总 + 人工复核',
                    'checked_by': '张产品', 'checked_at': '2026-12-07 15:30:00',
                })
            if status in ('已发布', '已归档'):
                for role in ['产品', '研发', '测试', '运维']:
                    insert(v, 'version_plan_release_signoffs', {
                        'version_no': ver, 'product_code': product, 'role': role,
                        'reviewer': {'产品': '张产品', '研发': '李研发', '测试': '王测试', '运维': '运维'}[role],
                        'verdict': '通过', 'comment': '同意发布', 'signed_at': release + ' 16:40:00',
                    })
    v.commit(); v.close()


def seed_demands():
    d = db('data/demand_order.db')
    v = db('data/version_plan.db')
    demand_rows = []
    idx = 0
    theme_pos = {p: 0 for p in THEMES}

    def next_theme(product):
        arr = THEMES[product]
        pos = theme_pos[product] % len(arr)
        theme_pos[product] += 1
        theme = arr[pos]
        return theme, pos

    def add(product, status, version_no='', version_status='', customer=None, priority=None):
        nonlocal idx
        idx += 1
        theme, pos = next_theme(product)
        no = '%s-REQ-%03d' % (product, idx)
        source = SOURCES[idx % len(SOURCES)]
        customer = customer or CUSTOMERS[idx % len(CUSTOMERS)]
        contact = CONTACTS[idx % len(CONTACTS)]
        priority = priority or PRIORITIES[idx % len(PRIORITIES)]
        level = 'L%d' % (1 + idx % 3)
        raised = day(-38 + idx)
        expected = day(10 + (idx % 40))
        title = theme
        description = ('%s 场景下，%s。当前基线版本 %s，需在不改变现网接口的前提下完成；'
                       '现场反馈集中在稳定性与可观测性，验收时需要提供对比数据。') % (
            customer, theme, version_no or '无版本')
        acceptance = ('1. %s 在正常、异常、断网三类场景均可复现通过；\n'
                      '2. 关键日志可检索，失败可回滚；\n'
                      '3. 不破坏既有接口与现网设备。') % theme
        reviewed = status not in ('待评审',)
        reviewed_at = (raised + ' 15:20:00') if reviewed else ''
        review_result = 'rejected' if status == '已关闭' else ('passed' if reviewed else '')
        close_source = ''
        close_reason = ''
        if status == '已关闭':
            close_source = 'review_reject'
            close_reason = '评审认为与 2027 年平台整合方案重复，暂不单独立项'
        order = {
            'no': no, 'title': title, 'source': source, 'source_ref': 'SRC-2026-%04d' % (800 + idx),
            'product_code': product, 'customer_name': customer, 'contact_name': contact,
            'remark': '演示数据：用于验证跨插件链路' if idx % 9 == 0 else '',
            'demand_type': DEMAND_TYPES[idx % len(DEMAND_TYPES)], 'priority': priority,
            'description': description, 'acceptance': acceptance, 'proposer': contact,
            'raised_at': raised + ' 10:00:00', 'expected_date': expected,
            'review_mode': '单人', 'confirmer': '周计划',
            'review_result': review_result,
            'review_note': '评审通过，进入方案设计' if review_result == 'passed' else close_reason,
            'reviewed_by': '张产品' if reviewed else '', 'reviewed_at': reviewed_at,
            'owner': '周计划', 'scheme_owner': '李研发' if status not in ('待评审', '待方案') else '',
            'scheme_participants': '王测试,赵开发' if status not in ('待评审', '待方案') else '',
            'scheme_output_date': (raised + ' 2 days') if False else (day(0) if status not in ('待评审', '待方案') else ''),
            'lead_group': '研发一部', 'dev_group': '研发一部', 'dev_owner': '李研发',
            'complete_date': day(-5) if status in ('已发布', '验收通过') else '',
            'version_no': version_no, 'level': level, 'level_source': '人工评定',
            'status': status, 'version_product': product if version_no else '',
            'close_reason': close_reason, 'close_source': close_source,
            'created_by': '周计划', 'created_at': raised + ' 09:50:00', 'updated_at': NOW,
            'test_plan_owner': '王测试' if status in ('待测试方案', '方案已定', '交付中', '待验收确认', '验收通过', '已发布') else '',
            'test_plan_participants': '吴测试' if status in ('待测试方案', '方案已定', '交付中', '待验收确认', '验收通过', '已发布') else '',
            'test_plan_output_date': day(-20) if status not in ('待评审', '待方案', '待测试方案') else '',
            'test_plan_locked_by': '王测试' if status not in ('待评审', '待方案', '待测试方案') else '',
            'test_plan_locked_at': (day(-18) + ' 16:00:00') if status not in ('待评审', '待方案', '待测试方案') else '',
            'wbs_project_name': '', 'wbs_task_count': 0,
        }
        oid = insert(d, 'demand_order_orders', order)
        order['id'] = oid
        demand_rows.append(order)

        if status not in ('待评审',):
            scheme_locked = status not in ('待方案', '待测试方案')
            plan_locked = status not in ('待评审', '待方案', '待测试方案')
            insert(d, 'demand_order_schemes', {
                'order_id': oid, 'level': level, 'decider': '张产品',
                'dev_plan': '%s：在 %s 模块新增状态机与回退分支；复用现有配置通道，异常时保留现场快照。' % (theme, product),
                'change_scope': '涉及 %s 的协议适配层、配置中心与日志；不改对外 AT 指令；升级包增加回滚校验。' % product,
                'self_test_points': '1. 正常流程贯通；2. 断电/断网恢复；3. 配置回读一致；4. 连续 24h 压测无内存增长。',
                'qa_test_points': '1. 主路径与异常路径；2. 老版本升级与新版本回滚；3. 与现网设备兼容；4. 日志与告警可追溯。',
                'scheme_output_date': day(-22),
                'dev_done_date': day(-2) if status in ('交付中', '待验收确认', '验收通过', '已发布') else '',
                'test_date': day(-12) if status in ('交付中', '待验收确认', '验收通过', '已发布') else '',
                'test_scope': '需求定制用例 + 基础回归',
                'test_plan_note': '按需求变更点补充异常注入与回滚验证',
                'note': '', 'is_current': 1,
                'locked_by': '张产品' if scheme_locked else '',
                'locked_at': (day(-20) + ' 18:00:00') if scheme_locked else '',
                'test_plan_owner': '王测试' if scheme_locked else '',
                'test_plan_participants': '吴测试' if scheme_locked else '',
                'test_plan_output_date': day(-18) if plan_locked else '',
                'test_plan_locked_by': '王测试' if plan_locked else '',
                'test_plan_locked_at': (day(-17) + ' 17:00:00') if plan_locked else '',
            })
            for action, detail in [
                ('review_passed', '评审通过，指定方案负责人 %s' % ('李研发' if scheme_locked else '待补充')),
                ('scheme_written', '方案与变更范围已填写，等待锁定' if not scheme_locked else '方案已锁定，进入测试方案设计'),
            ]:
                insert(d, 'demand_order_timeline', {
                    'order_id': oid, 'action': action, 'detail': detail,
                    'operator': '张产品', 'created_at': (raised + ' 15:30:00'),
                })
        return order

    # 已排期需求
    for product, ver, statuses in VERSION_PLAN:
        for status in statuses:
            add(product, status, ver, '', CUSTOMERS[(len(demand_rows) + 1) % len(CUSTOMERS)])

    # 未排期需求，穿插产品与优先级
    for status, count in UNPLANNED:
        for _ in range(count):
            prod = PRODUCTS[len(demand_rows) % len(PRODUCTS)][0]
            add(prod, status)

    d.commit(); d.close()
    v.close()
    return demand_rows


def seed_wbs(demand_rows):
    b = db()
    # 每个已有测试/交付阶段的版本建一个计划
    project_versions = []
    for product, ver, statuses in VERSION_PLAN:
        if not any(s in ('交付中', '待验收确认', '验收通过', '已发布') for s in statuses):
            continue
        project_versions.append((product, ver, statuses))
    project_map = {}
    task_total = 0
    for product, ver, statuses in project_versions:
        ver_row = next((x for x in VERSIONS if x[0] == product and x[1] == ver), None)
        start = day(-36)
        end = day(6) if ver_row[5] != '已发布' and ver_row[4] != '已发布' else day(-8)
        status = '已完成' if ver_row and ver_row[4] in ('已发布', '已归档', '待发布评审') else '进行中'
        pid = insert(b, 'wbs_projects', {
            'name': '%s %s 版本交付计划' % (product, ver),
            'description': '覆盖 %s %s 的需求开发、联调、转测与发布准备' % (product, ver),
            'owner': 'zhou.plan', 'participants': 'li.dev,wang.qa',
            'start_date': start, 'end_date': end, 'status': status,
            'created_at': NOW, 'updated_at': NOW, 'approver': '张产品',
            'approval_status': '已通过', 'project_type': '版本交付',
            'created_by': 'zhou.plan', 'product_code': product,
            'version_no': ver, 'version_product': product,
        })
        project_map[(product, ver)] = pid
        demands = [x for x in demand_rows if x['version_no'] == ver and x['version_product'] == product]
        for i, dem in enumerate(demands, 1):
            if dem['status'] in ('已发布', '验收通过'):
                task_status, progress = '已完成', 100
            elif dem['status'] == '待验收确认':
                task_status, progress = '已完成', 100
            elif dem['status'] == '交付中':
                task_status, progress = ('进行中', 55 + (i * 7) % 40) if product == 'PLT' and ver == '2.4.0' else ('已完成', 100)
            else:
                task_status, progress = '未开始', 0
            insert(b, 'wbs_tasks', {
                'project_id': pid, 'wbs_code': '1.%d' % i, 'parent_id': 0,
                'name': '需求交付 · %s' % dem['title'],
                'work_content': '按需求方案完成开发、自测、联调；输出转测包与自测记录。',
                'owner': 'admin' if (product == 'PLT' and i <= 2) else 'li.dev',
                'collaborators': 'wang.qa',
                'plan_start': day(-30 + i), 'plan_end': day(-3 + i) if product == 'PLT' and i <= 2 else day(-10 + i),
                'deliverable': '代码、自测记录、转测说明', 'status': task_status,
                'progress': progress, 'sort_order': i,
                'priority': 'P2中', 'attachment_path': '', 'participants': 'wang.qa',
                'notes': '', 'approval_status': '已通过',
                'remark': '演示数据，版本继承自需求工单', 'version_no': '',
                'version_product': '', 'task_type': '需求交付',
                'demand_no': dem['no'], 'version_mode': 'demand',
            })
            task_total += 1
    b.commit(); b.close()
    return project_map, task_total


def seed_testing(demand_rows):
    t = db('data/quality_testing.db')
    demand_by_no = {d['no']: d for d in demand_rows}
    versions = {(v[0], v[1]): v for v in VERSIONS}
    campaigns = {}
    baseline_ids = {}
    base_seq = 0

    # 基础用例：每个产品 15 条，跨版本复用
    for product, name, owner, desc in PRODUCTS:
        ids = []
        for i in range(1, 16):
            base_seq += 1
            code = 'BC-%s-%03d' % (product, i)
            themes = THEMES[product]
            title = '%s 基础回归 · %s' % (product, themes[(i - 1) % len(themes)])
            steps = ('1. 准备标准样机与基线配置；\n2. 执行 %s 主路径；\n'
                     '3. 注入一次断网/重启；\n4. 核对日志、告警与配置回读。') % themes[(i - 1) % len(themes)]
            cid = insert(t, 'qt_cases', {
                'campaign_id': 0, 'code': code, 'ref_code': 'BASE-%s-%02d' % (product, i),
                'title': title, 'requirement_id': 0, 'point_id': 0,
                'priority': ['高', '中', '中', '低'][i % 4],
                'case_type': '手动', 'test_env': '内场',
                'precondition': '基线版本已烧录，仪表与服务器可用',
                'steps': steps, 'expected': '主路径通过，异常可回滚，日志完整',
                'review_status': 'approved', 'final_reviewed_at': '2026-11-20 10:00:00',
                'deleted_at': None, 'deleted_by': '', 'created_at': NOW, 'updated_at': NOW,
                'design_method': '等价类 / 边界值', 'design_status': 'locked',
                'demand_no': '', 'demand_id': 0, 'case_kind': 'baseline',
                'product_code': product, 'module': '全模块', 'maintainer': 'wang.qa',
                'status': 'active', 'origin': 'seed', 'content_hash': hashlib.sha1(title.encode()).hexdigest(),
                'last_result': '', 'last_executed_at': '', 'origin_case_id': 0,
            })
            ids.append(cid)
        baseline_ids[product] = ids
        sid = insert(t, 'qt_case_suites', {
            'code': 'BS-%s-001' % product, 'name': '%s 基础回归套件' % product,
            'product_code': product, 'module': '全模块', 'owner': 'wang.qa',
            'description': '每次转测默认带入的 10 条基础回归用例，可按版本增补',
            'status': 'active', 'created_at': NOW, 'updated_at': NOW,
        })
        for seq, cid in enumerate(ids[:10], 1):
            insert(t, 'qt_case_suite_items', {'suite_id': sid, 'case_id': cid, 'seq': seq, 'created_at': NOW})

    req_cases = {}
    campaign_rows = []
    batch_rows = []
    for product, ver, camp_status, round_status, conclusion, confirm_status, ratio in TESTING_VERSIONS:
        vrow = versions[(product, ver)]
        demands = [d for d in demand_rows if d['version_no'] == ver and d['version_product'] == product]
        campaign_name = '%s %s 版本测试' % (product, ver)
        code = '%s-%s-2026' % (product, ver.replace('.', ''))
        cid = insert(t, 'qt_campaigns', {
            'name': campaign_name, 'product_code': product, 'target_version': ver,
            'owner': 'wang.qa', 'description': '覆盖 %d 条需求，关联 WBS 交付任务与版本发布门禁' % len(demands),
            'plan_release_date': vrow[7], 'status': camp_status,
            'created_by': 'admin', 'created_at': '2026-11-20 09:00:00',
            'archived_at': '2026-10-31 10:00:00' if round_status == '已完成' and ver == '3.5.0' else '',
            'updated_at': NOW, 'software_version_code': code, 'confirm_status': confirm_status,
        })
        campaigns[(product, ver)] = cid

        # 批次投影：版本链路和对外只读契约都读它
        total_cases = len(demands) * 2
        executed = int(round(total_cases * ratio))
        passed = max(0, executed - (1 if round_status in ('测试中', '已完成') and ratio < 0.99 else 0) - (1 if conclusion == '有条件通过' else 0))
        failed = total_cases - passed if round_status == '已完成' and conclusion != '通过' else (1 if executed and ratio < 1 else 0)
        batch_id = insert(t, 'dt_batches', {
            'batch_no': 'BT-2026-1208-%03d' % (len(batch_rows) + 1),
            'name': campaign_name, 'version_no': ver, 'product_code': product,
            'status': ('待测试' if confirm_status not in ('已接收', '已完成') else
                       ('测试完成' if round_status == '已完成' else '测试中')),
            'total': total_cases, 'passed': passed, 'failed': failed, 'blocked': 0,
            'conclusion': conclusion,
            'scope_json': json.dumps([{'no': d['no'], 'title': d['title']} for d in demands], ensure_ascii=False),
            'created_by': 'admin', 'created_at': '2026-11-20 09:10:00',
            'completed_by': '王测试' if round_status == '已完成' else '',
            'completed_at': NOW if round_status == '已完成' else None,
            'updated_at': NOW, 'round_id': 0, 'campaign_id': cid, 'report_url': '',
            'source': 'version_chain', 'confirm_status': '已完成' if round_status == '已完成' else confirm_status,
            'software_version_code': code, 'test_owner': 'wang.qa',
        })
        batch_rows.append({'id': batch_id, 'product': product, 'version': ver, 'demands': demands,
                           'total': total_cases, 'passed': passed, 'failed': failed, 'conclusion': conclusion})

        round_goal = '首轮转测：验证 %s %s 新增与变更需求，完成基础回归' % (product, ver)
        rid = insert(t, 'qt_rounds', {
            'campaign_id': cid, 'name': '%s %s 首轮' % (product, ver), 'description': round_goal,
            'iteration_no': 1, 'version_no': ver, 'is_release': 0,
            'start_date': vrow[6], 'end_date': vrow[7], 'status': round_status,
            'conclusion': conclusion, 'report_url': '', 'created_by': 'admin',
            'created_at': '2026-11-20 09:15:00', 'completed_by': '王测试' if round_status == '已完成' else '',
            'completed_at': NOW if round_status == '已完成' else None, 'updated_at': NOW,
            'batch_id': batch_id, 'case_snapshot': '', 'report_form': '', 'scope_mode': '全量',
            'started_at': '2026-11-25 09:00:00' if confirm_status == '已接收' else '',
            'closed_at': NOW if round_status == '已完成' else None,
        })
        t.execute('UPDATE dt_batches SET round_id=? WHERE id=?', (rid, batch_id))
        campaign_rows.append({'id': cid, 'product': product, 'version': ver, 'round_id': rid,
                              'batch_id': batch_id, 'demands': demands, 'status': round_status})

        demand_to_req = {}
        for i, d in enumerate(demands, 1):
            req_code = 'REQ-%s-%02d' % (product, i)
            req_id = insert(t, 'qt_requirements', {
                'campaign_id': cid, 'code': req_code, 'title': d['title'],
                'description': d['description'][:220], 'priority': d['priority'],
                'req_type': '功能', 'source': '版本规划', 'system_type': '嵌入式' if product != 'PLT' else 'Web',
                'module': product, 'developer': '李研发', 'tester': '王测试',
                'acceptance': d['acceptance'], 'demand_no': d['no'], 'demand_id': d['id'],
                'deleted_at': None, 'deleted_by': '', 'created_at': NOW, 'updated_at': NOW,
                'dev_plan': '按需求 %s 的实现方案完成开发与自测' % d['no'],
                'change_scope': '协议适配层、配置中心、日志；应用可回滚',
            })
            demand_to_req[d['no']] = req_id
            insert(t, 'qt_iter_reqs', {'round_id': rid, 'requirement_id': req_id, 'covered': 1, 'updated_at': NOW})
            ids = []
            for j in (1, 2):
                case_code = 'TC-%s-%02d' % (product, (i - 1) * 2 + j)
                case_title = '%s · %s' % (d['title'], '主路径' if j == 1 else '异常与回滚')
                case_id = insert(t, 'qt_cases', {
                    'campaign_id': cid, 'code': case_code, 'ref_code': 'CASE-%s-%02d' % (product, (i - 1) * 2 + j),
                    'title': case_title, 'requirement_id': req_id, 'point_id': 0,
                    'priority': d['priority'] if j == 1 else '中',
                    'case_type': '手动', 'test_env': '内场' if product != 'PLT' else '测试环境',
                    'precondition': '基线版本 %s 已就绪，测试数据已准备' % vrow[3],
                    'steps': '1. 按需求 %s 准备场景；\n2. 执行%s；\n3. 核对结果与日志。' % (d['no'], '主路径' if j == 1 else '断电/断网异常注入'),
                    'expected': '符合验收标准：%s' % d['acceptance'].split('\n')[0],
                    'review_status': 'approved', 'final_reviewed_at': '2026-11-25 10:00:00',
                    'deleted_at': None, 'deleted_by': '', 'created_at': NOW, 'updated_at': NOW,
                    'design_method': '等价类 / 边界值 / 故障注入', 'design_status': 'locked',
                    'demand_no': d['no'], 'demand_id': d['id'], 'case_kind': 'requirement',
                    'product_code': product, 'module': product, 'maintainer': 'wang.qa',
                    'status': 'active', 'origin': 'seed', 'content_hash': hashlib.sha1((d['no'] + case_title).encode()).hexdigest(),
                    'last_result': '', 'last_executed_at': '', 'origin_case_id': 0,
                })
                ids.append(case_id)
                insert(t, 'qt_req_case_links', {
                    'requirement_id': req_id, 'case_id': case_id, 'link_source': 'seed',
                    'content_hash': hashlib.sha1((d['no'] + case_title).encode()).hexdigest(),
                    'created_by': '王测试', 'created_at': NOW, 'deleted_at': None,
                })
                insert(t, 'qt_iter_cases', {'round_id': rid, 'case_id': case_id, 'created_at': NOW})
            req_cases[req_id] = ids

        # 每轮带入 4 条同产品基础用例，验证基础回归与需求用例分层
        for cid0 in baseline_ids[product][:4]:
            insert(t, 'qt_iter_cases', {'round_id': rid, 'case_id': cid0, 'created_at': NOW})

        # 转测单
        dev_confirm = confirm_status in ('待测试接收', '已接收', '已完成')
        test_accept = confirm_status in ('已接收', '已完成')
        sections = [
            {'kind': '新增设计', 'items': [{'content': d['title']} for d in demands[:3]]},
            {'kind': '回归缺陷', 'items': [{'content': '上一版本遗留 2 个低概率问题，本轮复测'}]},
        ]
        insert(t, 'qt_transfers', {
            'round_id': rid, 'software_version': code, 'hw_sn': '%s-SN-2608' % product,
            'download_url': 'http://build.local/%s/%s' % (product.lower(), ver),
            'product_manager': '张产品', 'test_manager': '王测试',
            'new_features': '\n'.join('%s %s' % (d['no'], d['title']) for d in demands),
            'new_feature_req_ids': json.dumps([demand_to_req[d['no']] for d in demands]),
            'regression_defects': '上一版本遗留缺陷 2 个，已在缺陷页挂接',
            'regression_defect_nos': '[]',
            'basic_features': '核心链路、升级回滚、日志与告警',
            'basic_feature_req_ids': '[]',
            'focus_points': '异常注入、掉电恢复、版本回滚',
            'updated_by': '王测试', 'updated_at': NOW,
            'sections_json': json.dumps(sections, ensure_ascii=False),
            'bundle_id': 0, 'software_version_code': code,
            'confirm_status': confirm_status,
            'dev_confirm_by': '张产品' if dev_confirm else '',
            'dev_confirm_at': '2026-11-24 16:00:00' if dev_confirm else '',
            'test_accept_by': '王测试' if test_accept else '',
            'test_accept_at': '2026-11-25 09:00:00' if test_accept else '',
            'scope_snapshot': json.dumps({'demands': [d['no'] for d in demands]}),
            'change_version': 2 if product == 'NB2' and ver == '3.6.0' else 0,
        })

        # 执行结果
        exec_ids = []
        all_case_rows = [(req_id, cid2, d) for d in demands
                         for req_id in [demand_to_req[d['no']]]
                         for cid2 in req_cases[req_id]]
        for seq, (req_id, case_id, d) in enumerate(all_case_rows):
            if seq >= executed:
                continue
            # 失败点：每个进行中的版本第一条异常用例失败；CM5 一条失败但已关闭
            fail = (seq == 1 and round_status == '测试中') or (product == 'CM5' and seq == 5)
            result = 'fail' if fail else 'pass'
            actual = '异常注入后恢复时间超出 30s，已登记缺陷' if fail else '符合预期，日志完整'
            eid = insert(t, 'qt_executions', {
                'round_id': rid, 'case_id': case_id, 'result': result, 'actual': actual,
                'executor': '王测试', 'exec_date': '2026-12-05' if round_status == '测试中' else '2026-12-02',
                'bug_no': '', 'defect_status': '', 'remark': '',
                'updated_at': NOW,
            })
            exec_ids.append((eid, req_id, case_id, result, d))
        for seq, cid0 in enumerate(baseline_ids[product][:4]):
            # 双确认前不能执行：待研发确认/待测试接收不生成执行记录。
            if (confirm_status == '已完成' and seq < 4) or (confirm_status == '已接收' and seq < 2):
                insert(t, 'qt_executions', {
                    'round_id': rid, 'case_id': cid0, 'result': 'pass',
                    'actual': '基础回归通过', 'executor': '王测试', 'exec_date': '2026-12-05',
                    'bug_no': '', 'defect_status': '', 'remark': '', 'updated_at': NOW,
                })

        # 批次需求行回填
        for d in demands:
            failed_n = 1 if any(x[3] == 'fail' and x[4]['no'] == d['no'] for x in exec_ids) else 0
            insert(t, 'dt_items', {
                'batch_id': batch_id, 'order_id': d['id'], 'order_no': d['no'],
                'title': d['title'], 'version_no': ver, 'acceptance': d['acceptance'],
                'test_points': '主路径 + 异常回滚', 'result': '不通过' if failed_n else ('通过' if round_status == '已完成' else '测试中'),
                'note': '演示数据投影', 'tested_by': '王测试', 'tested_at': NOW,
                'requirement_id': demand_to_req[d['no']], 'demand_no': d['no'],
                'case_total': 2, 'case_pass': 1 if failed_n else 2, 'case_fail': failed_n,
                'case_blocked': 0,
            })
    t.commit(); t.close()
    return campaigns, campaign_rows, batch_rows, req_cases, demand_by_no


def seed_defects(campaigns, campaign_rows, req_cases):
    t = db('data/quality_testing.db')
    # 为每个失败执行补缺陷；再补充不同状态的历史缺陷
    bug_seq = 0
    defect_specs = [
        ('NB2', '3.6.0', 0, '待修复', '异常注入后业务恢复时间 42s，超过验收要求的 30s；重复三次均可复现。'),
        ('GW2', '4.2.0', 0, '待定位', '双 WAN 切换时偶发丢 2 个心跳包，现网监控会误判离线。'),
        ('CM5', '2.0.0', 3, '已关闭', '掉电日志落盘后首次启动缺少分区标识，已修复并复测通过。'),
        ('NB2', '3.5.0', 3, '已关闭', 'OTA 断点续传在弱网下重试次数偏多，已优化并随 3.5.0 发布。'),
        ('GW2', '4.1.0', 1, '已关闭', '设备离线告警恢复后未自动清除，已修复。'),
        ('NB2', '3.6.0', 2, '待验证', 'eDRX 唤醒后首包时延抖动 ±80ms，研发已提交修复包，待复测。'),
        ('GW2', '4.2.0', 3, '修复中', 'Modbus 批量下发 200 点时偶发超时，定位为串口缓冲不足。'),
        ('CM5', '2.0.0', 0, '待修复', '低温 -30℃ 冷启动偶发一次失败，需增加预热重试。'),
        ('NB2', '3.6.0', 1, '重新打开', '多频段切换后驻留策略未生效，修复后复测仍偶发。'),
        ('GW2', '4.2.0', 2, '待修复', '边缘规则离线运行时内存每小时增长 3MB。'),
        ('CM5', '2.0.0', 1, '已关闭', 'CAN 唤醒后休眠状态不一致，已限流修复。'),
        ('NB2', '3.5.0', 2, '已关闭', '待机电流高于目标 0.2mA，已优化。'),
    ]
    for product, ver, demand_idx, status, desc in defect_specs:
        bug_seq += 1
        camp = campaigns.get((product, ver))
        row = next((x for x in campaign_rows if x['product'] == product and x['version'] == ver), None)
        if not camp or not row:
            continue
        # 关联该任务的一条需求与用例，保证缺陷页能追溯
        dem = row['demands'][min(demand_idx, len(row['demands']) - 1)]
        req = one(t, 'SELECT id FROM qt_requirements WHERE campaign_id=? AND demand_no=? LIMIT 1', (camp, dem['no']))
        case = one(t, 'SELECT id FROM qt_cases WHERE requirement_id=? ORDER BY id LIMIT 1', (req['id'],)) if req else None
        exec_row = one(t, 'SELECT id FROM qt_executions WHERE round_id=? AND case_id=? LIMIT 1', (row['round_id'], case['id'])) if case else None
        insert(t, 'qt_defects', {
            'campaign_id': camp, 'round_id': row['round_id'], 'requirement_id': req['id'] if req else 0,
            'case_id': case['id'] if case else 0, 'point_id': 0, 'description': desc, 'zentao_url': '',
            'status': status, 'exec_id': exec_row['id'] if exec_row else 0, 'created_by': '王测试', 'created_at': NOW,
            'updated_at': NOW, 'bug_no': 'BUG-2026-1208-%03d' % bug_seq,
            'found_round': row['round_id'],
            'verified_round': row['round_id'] if status in ('已关闭', '待验证') else 0,
            'verified_by': '王测试' if status in ('已关闭', '待验证') else '',
            'verified_at': NOW if status in ('已关闭', '待验证') else '',
            'reopen_count': 1 if status == '重新打开' else 0,
            'severity': ['严重', '一般', '轻微', '致命'][bug_seq % 4],
            'priority': ['P1', 'P2', 'P3', 'P0'][bug_seq % 4],
            'defect_type': ['功能', '性能', '兼容性', '界面'][bug_seq % 4],
            'assignee': '李研发',
            'environment': ['内场', '外场', '实验室'][bug_seq % 3],
            'found_version': ver,
            'reproduce_steps': '1. 按 %s %s 基线准备样机；\n2. 执行异常场景；\n3. 连续观察 3 次并记录日志。'
                                % (product, ver),
            'expected_result': '业务连续、日志完整、失败可回滚',
            'actual_result': desc,
            'resolution': '已修复并复测通过' if status == '已关闭' else '',
        })
    t.commit(); t.close()


def seed_transfer_changes(campaigns):
    t = db('data/quality_testing.db')
    camp = campaigns.get(('NB2', '3.6.0'))
    if not camp:
        return
    tr = one(t, 'SELECT * FROM qt_transfers WHERE round_id=(SELECT id FROM qt_rounds WHERE campaign_id=? ORDER BY id DESC LIMIT 1)', (camp,))
    if not tr:
        return
    for i, (field, old, new, reason) in enumerate([
        ('重点关注', '深睡电流', '深睡电流、弱网重连', '现场新增弱网场景'),
        ('被测文件校验值', 'NB2_3.6.0_rc1', 'NB2_3.6.0_rc2', '修复频偏补偿后重新出包'),
        ('回归缺陷', '2 个', '3 个', '新增一个上一版本遗留问题'),
    ], 1):
        insert(t, 'qt_transfer_changes', {
            'transfer_id': tr['id'], 'field': field, 'old_value': old, 'new_value': new,
            'reason': reason, 'operator': '王测试', 'created_at': '2026-12-0%d 10:0%d:00' % (i + 4, i),
        })
    t.commit(); t.close()


def seed_logs(demand_rows):
    v = db('data/version_plan.db')
    for i in range(1, 21):
        dem = demand_rows[i % len(demand_rows)]
        insert(v, 'version_plan_logs', {
            'obj_type': 'demand', 'obj_no': dem['no'],
            'action': ['纳入版本', '调整优先级', '挂起', '恢复'][i % 4],
            'detail': '演示数据：版本 %s 的需求池操作' % (dem['version_no'] or '待排期'),
            'operator': '张产品', 'created_at': '2026-12-%02d 10:%02d:00' % (1 + i % 7, i % 60),
        })
    v.commit(); v.close()


def seed_platform_logs(demand_rows):
    b = db()
    rows = [
        ('需求工单管理', '登记需求', '%s %s' % (demand_rows[0]['no'], demand_rows[0]['title']), '周计划', '2026-12-08 08:45:00'),
        ('需求工单管理', '评审通过', '%s 评审要做，指定方案负责人李研发' % demand_rows[0]['no'], '张产品', '2026-12-08 09:05:00'),
        ('版本规划管理', '新建版本', 'CM5 2.0.0 发布版本，冻结日 2026-11-18', '张产品', '2026-12-07 16:10:00'),
        ('版本规划管理', '范围冻结', 'NB2 3.6.0 需求范围冻结，共 6 条需求', '张产品', '2026-11-24 18:00:00'),
        ('版本规划管理', '提交发布评审', 'CM5 2.0.0 提交发布评审，等待产品经理签核', '张产品', '2026-12-07 16:20:00'),
        ('WBS计划管理', '从版本导入需求', 'NB2 3.6.0 展开 6 条需求交付任务', '周计划', '2026-11-25 10:20:00'),
        ('WBS计划管理', '任务完成', 'NB2-REQ-006 双卡切换与业务连续性开发完成', '李研发', '2026-12-05 17:40:00'),
        ('部门测试管理', '版本转测', 'NB2 3.6.0 提交转测，软件版本编号 NB2-360-2026', '李研发', '2026-12-03 15:30:00'),
        ('部门测试管理', '研发侧确认', 'NB2 3.6.0 转测单研发侧确认通过', '张产品', '2026-12-03 16:00:00'),
        ('部门测试管理', '测试侧接测', 'NB2 3.6.0 测试负责人接测，开始执行用例', '王测试', '2026-12-04 09:00:00'),
        ('部门测试管理', '登记缺陷', 'BUG-2026-1208-001 异常恢复时间超 30s', '王测试', '2026-12-05 11:20:00'),
        ('部门测试管理', '缺陷修复', 'BUG-2026-1208-001 已提交修复包，待验证', '李研发', '2026-12-07 14:10:00'),
        ('部门测试管理', '执行用例', 'NB2 3.6.0 执行 8/12 条，7 过 1 败', '王测试', '2026-12-07 17:30:00'),
        ('部门测试管理', '完成测试', 'GW2 4.1.0 测试完成，结论通过', '王测试', '2026-09-24 16:00:00'),
        ('版本规划管理', '版本发布', 'GW2 4.1.0 发布，需求与测试结论已归档', '张产品', '2026-09-25 17:30:00'),
    ]
    for module, action, detail, operator, created in rows:
        insert(b, 'operation_logs', {'module': module, 'action': action, 'detail': detail,
                                     'operator': operator, 'created_at': created})
    b.commit(); b.close()


def main():
    clear_all()
    seed_users()
    seed_products_versions()
    demands = seed_demands()
    seed_wbs(demands)
    campaigns, rows, batches, req_cases, _ = seed_testing(demands)
    seed_defects(campaigns, rows, req_cases)
    seed_transfer_changes(campaigns)
    seed_logs(demands)
    seed_platform_logs(demands)
    print('OK', ROOT)
    print('products=%d versions=%d demands=%d campaigns=%d batches=%d' % (
        len(PRODUCTS), len(VERSIONS), len(demands), len(campaigns), len(batches)))


if __name__ == '__main__':
    main()
