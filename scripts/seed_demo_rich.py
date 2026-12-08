# -*- coding: utf-8 -*-
"""v17.8.12.1 增强演示数据：在原有全场景种子上扩展为多产品、多版本、多任务。

用法：
    python scripts/seed_demo_rich.py <环境根目录>

只调用并扩展现有 seed_demo_v17810.py，不复制其数据逻辑；运行后仍保持
需求单号在需求工单、版本规划、WBS、部门测试、交付批次五处一致。
"""
import os
import sys
import hashlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import seed_demo_v17810 as S

EXTRA_PRODUCTS = [
    ('NB3', '通信模组 NB3', 'li.pm', 'RedCap 增强型通信模组，面向电力与安防场景'),
    ('GW3', '边缘网关 GW3', 'chen.pm', '边缘计算网关，支持容器化规则与本地缓存'),
    ('CM6', '车载通信模组 CM6', 'chen.pm', '车规级多网络通信模组，面向出口车型'),
    ('AE1', '车路协同终端 AE1', 'zhou.pm', '路侧通信与边缘计算一体化终端'),
]

EXTRA_VERSIONS = [
    ('NB2', '3.8.0', '迭代', '3.7.0', '规划中', '2027-02-10', '2027-02-18', '2027-02-26', 'GNSS,低功耗', '江苏移动'),
    ('NB2', '3.9.0', '迭代', '3.8.0', '开发中', '2027-03-05', '2027-03-15', '2027-03-22', '多频段,OTA', '南方电网'),
    ('NB2', '4.0.0', '迭代', '3.9.0', '开发中', '2027-03-20', '2027-03-28', '2027-04-05', '安全启动,诊断', '重庆城投水务'),
    ('GW2', '4.4.0', '迭代', '4.3.0', '开发中', '2027-02-15', '2027-02-25', '2027-03-05', 'Modbus,缓存补传', '浙江利尔达'),
    ('NB3', '5.0.0', '发布', '4.9.0', '已发布', '2026-09-18', '2026-09-28', '2026-10-08', 'RedCap,低功耗', '南方电网'),
    ('NB3', '5.1.0', '迭代', '5.0.0', '测试中', '2026-11-28', '2026-12-15', '2026-12-22', '多频段,弱网重连', '南方电网,江苏移动'),
    ('NB3', '5.2.0', '迭代', '5.1.0', '规划中', '2027-02-01', '2027-02-10', '2027-02-18', 'GNSS,安全启动', '江苏移动'),
    ('GW3', '6.0.0', '发布', '5.9.0', '已发布', '2026-08-20', '2026-09-01', '2026-09-10', '容器,双WAN', '南方电网'),
    ('GW3', '6.1.0', '迭代', '6.0.0', '待发布评审', '2026-11-15', '2026-12-06', '2026-12-16', '边缘规则,缓存', '浙江利尔达'),
    ('GW3', '6.2.0', '迭代', '6.1.0', '规划中', '2027-01-25', '2027-02-03', '2027-02-12', '容器编排,日志', '内部'),
    ('CM6', '3.0.0', '发布', '2.9.0', '测试中', '2026-11-25', '2026-12-12', '2026-12-20', '安全启动,多网络', '合肥蔚来'),
    ('CM6', '3.1.0', '迭代', '3.0.0', '规划中', '2027-02-08', '2027-02-16', '2027-02-24', '紧急呼叫,诊断', '长安汽车'),
    ('AE1', '1.0.0', '发布', '0.9.0', '开发中', '2026-12-10', '2027-01-08', '2027-01-16', 'V2X,边缘计算', '重庆城投水务'),
    ('PLT', '3.0.0', '迭代', '2.5.0', '开发中', '2026-12-18', '2027-01-06', '2027-01-15', '工作台,插件市场', '内部'),
]

EXTRA_THEMES = {
    'NB3': [
        'RedCap 接入成功率优化', '弱网下重连风暴抑制', '低功耗待机电流优化',
        '多频段切换驻留策略', 'OTA 断点续传与回滚', '空口日志脱敏',
        '电力专网参数自适应', 'GNSS 辅助定位', '异常掉电恢复',
        '双卡业务连续性', '温度分级降频', '出厂参数批量校验',
    ],
    'GW3': [
        '容器化规则离线运行', '双 WAN 故障切换', '边缘缓存补传',
        'Modbus 批量下发', '设备离线分级告警', '远程命令二次确认',
        '看门狗复位策略', 'NTP 时钟漂移校正', 'LAN 口限速',
        '多客户端并发接入', '日志轮转与检索', '配置回滚',
    ],
    'CM6': [
        '低温冷启动优化', 'A/B 分区原子升级', '安全启动签名校验',
        '地下车库网络切换', 'CAN 唤醒一致性', '掉电日志落盘',
        '紧急呼叫链路优先级', '休眠漏电流优化', '诊断通道加固',
        '多网络并发策略', '整车电磁干扰复测', '车规温度降额',
    ],
    'AE1': [
        'V2X 消息收发时延', '路侧边缘计算任务调度', '断网本地缓存',
        'GNSS 与蜂窝联合定位', '设备远程升级回滚', '多路口数据聚合',
        '雷视融合数据接入', '低时延告警推送', '设备防拆告警',
        '边缘节点离线自治', '日志与证据留存', '供电异常恢复',
    ],
}

EXTRA_VERSION_PLAN = [
    ('NB2', '3.8.0', ['方案已定'] * 3),
    ('NB2', '3.9.0', ['交付中'] * 4 + ['待验收确认']),
    ('NB2', '4.0.0', ['验收通过'] * 3),
    ('GW2', '4.4.0', ['交付中'] * 3 + ['验收通过']),
    ('NB3', '5.0.0', ['已发布'] * 4),
    ('NB3', '5.1.0', ['交付中'] * 4 + ['待验收确认']),
    ('NB3', '5.2.0', ['方案已定'] * 3),
    ('GW3', '6.0.0', ['已发布'] * 4),
    ('GW3', '6.1.0', ['验收通过'] * 2 + ['交付中'] * 2),
    ('GW3', '6.2.0', ['方案已定'] * 3),
    ('CM6', '3.0.0', ['交付中'] * 4 + ['待验收确认']),
    ('CM6', '3.1.0', ['方案已定'] * 3),
    ('AE1', '1.0.0', ['交付中'] * 3),
    ('PLT', '3.0.0', ['交付中'] * 2 + ['待验收确认']),
]

EXTRA_TESTING_VERSIONS = [
    ('NB3', '5.0.0', 'active', '已完成', '通过', '已完成', 1.0),
    ('NB3', '5.1.0', 'active', '测试中', '', '已接收', 0.50),
    ('GW3', '6.0.0', 'active', '已完成', '通过', '已完成', 1.0),
    ('GW3', '6.1.0', 'active', '待测试接收', '', '待测试接收', 0.0),
    ('CM6', '3.0.0', 'active', '待研发确认', '', '待研发确认', 0.0),
    ('NB2', '3.9.0', 'active', '待研发确认', '', '待研发确认', 0.0),
    ('GW2', '4.4.0', 'active', '测试中', '', '已接收', 0.20),
    ('PLT', '3.0.0', 'active', '待测试接收', '', '待测试接收', 0.0),
    ('AE1', '1.0.0', 'active', '待研发确认', '', '待研发确认', 0.0),
]

EXTRA_UNPLANNED = [('待评审', 14), ('待方案', 10), ('待测试方案', 8),
                   ('方案已定', 6), ('挂起', 4), ('已关闭', 4)]

EXTRA_DEFECT_STATUS = ['待修复', '待定位', '修复中', '待验证', '已关闭', '重新打开']


def augment_constants():
    S.PRODUCTS.extend(EXTRA_PRODUCTS)
    S.THEMES.update(EXTRA_THEMES)
    S.VERSIONS.extend(EXTRA_VERSIONS)
    S.VERSION_PLAN.extend(EXTRA_VERSION_PLAN)
    S.TESTING_VERSIONS.extend(EXTRA_TESTING_VERSIONS)
    S.UNPLANNED.extend(EXTRA_UNPLANNED)


def add_shared_test_design(demand_rows):
    """补齐需求工单「测试方案」公共资产：每条需求 2 条定制用例，供新任务转测复制。

    否则版本虽然有需求，但需求侧从未录入测试方案，新建任务会出现“需求 3 条、范围 0 条”，
    既不真实，也掩盖转测复制链路的问题。
    """
    t = S.db('data/quality_testing.db')
    made_req = made_case = 0
    for idx, dem in enumerate(demand_rows, 1):
        if t.execute('SELECT 1 FROM qt_requirements WHERE campaign_id=0 AND demand_no=? AND deleted_at IS NULL',
                     (dem['no'],)).fetchone():
            continue
        req_id = S.insert(t, 'qt_requirements', {
            'campaign_id': 0, 'code': dem['no'], 'title': dem['title'],
            'description': dem['description'][:400], 'priority': dem['priority'],
            'req_type': '性能' if '性能' in (dem.get('demand_type') or '') else '功能',
            'source': dem.get('source') or '需求工单', 'system_type': 'Web' if dem['product_code'] == 'PLT' else '嵌入式',
            'module': dem['product_code'], 'developer': dem.get('dev_owner') or '李研发',
            'tester': '王测试', 'acceptance': dem['acceptance'],
            'demand_no': dem['no'], 'demand_id': dem['id'],
            'created_at': S.NOW, 'updated_at': S.NOW,
            'dev_plan': '按需求 %s 的实现方案完成开发与自测' % dem['no'],
            'change_scope': '协议适配层、配置中心、日志；应用可回滚',
        })
        made_req += 1
        for j, suffix in enumerate(('主路径', '异常与回滚'), 1):
            title = '%s · %s' % (dem['title'], suffix)
            code = 'SHD-%s-%02d' % (dem['product_code'], (idx - 1) * 2 + j)
            case_id = S.insert(t, 'qt_cases', {
                'campaign_id': 0, 'code': code, 'ref_code': 'SHD-%s-%02d' % (dem['product_code'], (idx - 1) * 2 + j),
                'title': title, 'requirement_id': req_id, 'point_id': 0,
                'priority': dem['priority'] if j == 1 else '中',
                'case_type': '手动', 'test_env': '内场' if dem['product_code'] != 'PLT' else '测试环境',
                'precondition': '版本基线包已就绪，测试数据已准备',
                'steps': '1. 按需求 %s 准备场景；\n2. 执行%s；\n3. 核对结果与日志。' % (dem['no'], suffix),
                'expected': '符合验收标准：%s' % dem['acceptance'].split('\n')[0],
                'review_status': 'approved', 'final_reviewed_at': S.NOW,
                'deleted_at': None, 'deleted_by': '', 'created_at': S.NOW, 'updated_at': S.NOW,
                'design_method': '等价类 / 边界值 / 故障注入', 'design_status': 'locked',
                'demand_no': dem['no'], 'demand_id': dem['id'], 'case_kind': 'requirement',
                'product_code': dem['product_code'], 'module': dem['product_code'], 'maintainer': 'wang.qa',
                'status': 'active', 'origin': 'seed',
                'content_hash': hashlib.sha1((dem['no'] + title).encode()).hexdigest(),
                'last_result': '', 'last_executed_at': '', 'origin_case_id': 0,
            })
            S.insert(t, 'qt_req_case_links', {
                'requirement_id': req_id, 'case_id': case_id, 'link_source': 'seed',
                'content_hash': hashlib.sha1((dem['no'] + title).encode()).hexdigest(),
                'created_by': '王测试', 'created_at': S.NOW, 'deleted_at': None,
            })
            made_case += 1
    t.commit(); t.close()
    return made_req, made_case


def add_bundles_and_artifacts():
    """给每个测试任务补一个有效转测包与主包/配套文件，覆盖文件管理页。"""
    root = os.path.join(S.ROOT, 'data', 'quality_testing_uploads', 'artifacts')
    t = S.db('data/quality_testing.db')
    rows = t.execute('SELECT c.id cid, c.product_code, c.target_version, r.id rid, r.name rname '
                     'FROM qt_campaigns c JOIN qt_rounds r ON r.campaign_id=c.id '
                     'ORDER BY c.id, r.id').fetchall()
    made = 0
    for row in rows:
        cid, rid = int(row['cid']), int(row['rid'])
        folder = os.path.join(root, str(cid), str(rid))
        os.makedirs(folder, exist_ok=True)
        bundle_no = 'TB-%s-%03d' % (row['product_code'] or 'P', cid)
        b = t.execute('SELECT id FROM qt_transfer_bundles WHERE campaign_id=? ORDER BY id DESC LIMIT 1',
                      (cid,)).fetchone()
        if not b:
            bid = S.insert(t, 'qt_transfer_bundles', {
                'bundle_no': bundle_no, 'campaign_id': cid, 'round_id': rid,
                'version_no': row['target_version'], 'status': '有效',
                'primary_artifact_id': 0, 'external_link': '',
                'external_note': '', 'note': '演示数据：本轮转测包',
                'created_by': '王测试', 'created_at': S.NOW,
                'superseded_at': '', 'superseded_by': '',
            })
        else:
            bid = int(b['id'])
        for idx, (fname, role, primary) in enumerate([
                ('%s_%s_主包.zip' % (row['product_code'], row['target_version']), '主包', 1),
                ('%s_%s_自测记录.pdf' % (row['product_code'], row['target_version']), '配套文件', 0)]):
            stored = 'demo_%s_%s_%s' % (cid, rid, 'main.zip' if primary else 'selftest.pdf')
            path = os.path.join(folder, stored)
            data = ('DEMO PACKAGE %s %s\n' % (row['product_code'], row['target_version']) +
                    ('主包内容占位，仅用于演示下载与文件管理。\n' if primary else
                     '自测记录占位，仅用于演示配套文件。\n')).encode('utf-8')
            with open(path, 'wb') as fh:
                fh.write(data)
            sha = hashlib.sha256(data).hexdigest()
            aid = S.insert(t, 'qt_artifacts', {
                'campaign_id': cid, 'round_id': rid, 'bundle_id': bid,
                'category': '发布版本包', 'title': fname, 'file_name': fname,
                'stored_name': stored, 'size': len(data),
                'note': '演示数据：转测包文件', 'uploaded_by': '王测试',
                'uploaded_at': S.NOW, 'sha256': sha, 'is_primary': primary,
                'file_role': role,
            })
            if primary:
                t.execute('UPDATE qt_transfer_bundles SET primary_artifact_id=? WHERE id=?', (aid, bid))
        t.execute('UPDATE qt_transfers SET bundle_id=? WHERE round_id=?', (bid, rid))
        made += 1
    t.commit(); t.close()
    return made


def add_extra_defects():
    """在种子已有 12 条缺陷基础上，按任务补全严重程度、优先级、环境、复现步骤等字段。"""
    t = S.db('data/quality_testing.db')
    rows = t.execute('SELECT c.id cid, c.product_code, c.target_version, r.id rid, r.status rstatus '
                     'FROM qt_campaigns c JOIN qt_rounds r ON r.campaign_id=c.id ORDER BY c.id').fetchall()
    extra = 0
    for n, row in enumerate(rows, 1):
        cid, rid = int(row['cid']), int(row['rid'])
        reqs = t.execute('SELECT id, demand_no, title FROM qt_requirements WHERE campaign_id=? LIMIT 3',
                         (cid,)).fetchall()
        for k in range(2):
            req = reqs[(n + k) % len(reqs)] if reqs else None
            case = t.execute('SELECT id FROM qt_cases WHERE campaign_id=? AND requirement_id=? LIMIT 1',
                             (cid, req['id'] if req else 0)).fetchone()
            status = EXTRA_DEFECT_STATUS[(n + k) % len(EXTRA_DEFECT_STATUS)]
            bug_no = 'BUG-2026-1208-%03d' % (20 + extra)
            extra += 1
            severity = ['严重', '一般', '轻微', '致命'][(n + k) % 4]
            priority = ['P1', 'P2', 'P3', 'P0'][(n + k) % 4]
            dtype = ['功能', '性能', '兼容性', '界面'][(n + k) % 4]
            desc = ('%s %s 在%s场景下出现异常：%s；重复 3 次可复现，需研发确认修复方案。'
                    % (row['product_code'], row['target_version'],
                       ['内场', '外场', '实验室'][(n + k) % 3],
                       req['title'] if req else '关键链路'))
            resolution = '已修复并复测通过' if status == '已关闭' else ''
            S.insert(t, 'qt_defects', {
                'campaign_id': cid, 'round_id': rid,
                'requirement_id': req['id'] if req else 0,
                'case_id': case['id'] if case else 0, 'point_id': 0,
                'description': desc, 'zentao_url': '',
                'status': status, 'exec_id': 0, 'created_by': '王测试',
                'created_at': S.NOW, 'updated_at': S.NOW, 'bug_no': bug_no,
                'found_round': rid, 'verified_round': rid if status in ('已关闭', '待验证') else 0,
                'verified_by': '王测试' if status in ('已关闭', '待验证') else '',
                'verified_at': S.NOW if status in ('已关闭', '待验证') else '',
                'reopen_count': 1 if status == '重新打开' else 0,
                'severity': severity, 'priority': priority, 'defect_type': dtype,
                'assignee': '李研发', 'environment': ['内场', '外场', '实验室'][(n + k) % 3],
                'found_version': row['target_version'],
                'reproduce_steps': '1. 按版本基线准备样机；\n2. 执行%s业务；\n3. 注入断网/重启后观察 3 次。'
                                   % (req['title'] if req else '关键链路'),
                'expected_result': '业务连续、日志完整、失败可回滚',
                'actual_result': '出现异常，详见描述',
                'resolution': resolution,
            })
    t.commit(); t.close()
    return extra


def add_reports():
    t = S.db('data/quality_testing.db')
    rows = t.execute("SELECT c.id cid, c.target_version, r.id rid FROM qt_campaigns c "
                     "JOIN qt_rounds r ON r.campaign_id=c.id WHERE r.status='已完成' ORDER BY c.id").fetchall()
    added = 0
    for row in rows:
        t.execute('INSERT INTO qt_reports(round_id, title, url, uploaded_by, uploaded_at) VALUES (?,?,?,?,?)',
                  (row['rid'], '%s %s 测试报告' % (row['target_version'], '版本'),
                   '/quality_testing/rounds/%s/report.html' % row['rid'],
                   '王测试', S.NOW))
        added += 1
    t.commit(); t.close()
    return added


def main():
    augment_constants()
    S.main()
    d = S.db('data/demand_order.db')
    demand_rows = [dict(r) for r in d.execute(
        'SELECT id, no, title, description, priority, demand_type, source, product_code, '
        'acceptance, dev_owner FROM demand_order_orders ORDER BY id').fetchall()]
    d.close()
    shared_req, shared_case = add_shared_test_design(demand_rows)
    bundles = add_bundles_and_artifacts()
    defects = add_extra_defects()
    reports = add_reports()
    t = S.db('data/quality_testing.db')
    counts = {
        'products': len(S.PRODUCTS),
        'versions': len(S.VERSIONS),
        'campaigns': t.execute('SELECT COUNT(*) FROM qt_campaigns').fetchone()[0],
        'cases': t.execute("SELECT COUNT(*) FROM qt_cases WHERE deleted_at IS NULL").fetchone()[0],
        'baseline': t.execute("SELECT COUNT(*) FROM qt_cases WHERE deleted_at IS NULL AND case_kind='baseline'").fetchone()[0],
        'shared_req': shared_req,
        'shared_cases': shared_case,
        'defects': t.execute('SELECT COUNT(*) FROM qt_defects').fetchone()[0],
        'bundles': t.execute('SELECT COUNT(*) FROM qt_transfer_bundles').fetchone()[0],
        'reports': t.execute('SELECT COUNT(*) FROM qt_reports').fetchone()[0],
    }
    t.close()
    print('RICH_OK', counts, 'new_bundles=%d new_defects=%d new_reports=%d' % (bundles, defects, reports))


if __name__ == '__main__':
    main()
