# -*- coding: utf-8 -*-
"""部门测试（测试管理）数据层：建表、权限、范围推导、平台契约同步。

设计要点
- 数据落 data/dept_testing.db（插件独立库），全部表以 qt_ 前缀经平台统一入口登记。
- 保留 dt_batches / dt_items 两张平台契约表：需求工单详情、版本规划发布门禁继续读它们。
  批次由「迭代版本」自动派生，不再人工建批次。
- 权限：平台管理员=测试管理员；其余账号=测试员（可看全部、只改自己创建的任务）；guest 只读。
"""
import hashlib
import json
import os
import re
import threading

import perms
from plugins import listkit
import time
from datetime import datetime

from plugin_system import create_plugin_table, get_plugin_db, _plugin_db_path

PID = 'dept_testing'
_CODE_LOCK = threading.Lock()
_ENSURE_LOCK = threading.Lock()
_ENSURE_DONE = False

# 逻辑表名 → 实际表名缓存
_T = {}

RESULTS = ['pass', 'fail', 'blocked', 'notrun']
# 用例分类 / 测试环境 / 测试方法允许测试人员自由填写；这些只是录入时的建议值，
# 不再作为“只能从固定下拉里选”的硬枚举。筛选项仍从库内实际出现的值动态生成。
CASE_TYPE_DEFAULTS = ['功能', '接口', '异常', '边界', '性能', '安全', '回归', '兼容性', '手动', '自动化']
TEST_ENV_DEFAULTS = ['内场', '外场', '实验室', '模拟环境', '现网', '客户环境']
DESIGN_METHOD_DEFAULTS = ['等价类', '边界值', '等价类+边界值', '判定表', '因果图', '场景法',
                          '正交试验法', '错误推测', '探索性测试', '故障注入']
RESULT_LABEL = {'pass': '通过', 'fail': '不通过', 'blocked': '阻塞', 'notrun': '未执行'}
RESULT_TO_DT = {'pass': '通过', 'fail': '不通过', 'blocked': '阻塞', 'notrun': '待测试'}
RESULT_FROM_DT = {'通过': 'pass', '不通过': 'fail', '阻塞': 'blocked', '待测试': 'notrun'}

# v17.9.41.0：状态收成 4 步 + 挂起，并取消“接单/确认”这一步
#   待修复 → 修复中 → 待验证 → 已关闭，挂起=延期
#   库里历史值 '已解决' 保留为内部码（大量统计/结论码与它同字），
#   界面统一显示“待验证”，避免“已解决其实还没验证”的歧义。
# v17.11.2.0：字典收敛到 app/enums.py，这里只保留别名，避免出现第二份。
try:
    from enums import (DEFECT_STATUS, DEFECT_STATUS_UI, DEFECT_STATUS_LABEL,
                       DEFECT_STATUS_VALUE, ROUND_STATUS)
except ImportError:  # 兼容以包方式启动
    from app.enums import (DEFECT_STATUS, DEFECT_STATUS_UI, DEFECT_STATUS_LABEL,
                           DEFECT_STATUS_VALUE, ROUND_STATUS)

# v17.11.4.0：状态判定统一走 status_rules，这里不再手写状态字符串比较
try:
    from status_rules import defect_open_where
except ImportError:  # 兼容以包方式启动
    from app.status_rules import defect_open_where


def status_label(value):
    """内部状态码 → 界面文案（历史值也一起收敛）。"""
    v = (value or '').strip()
    return DEFECT_STATUS_LABEL.get(v, v)


def status_value(label):
    """界面文案 → 内部状态码；认不出就原样返回。"""
    v = (label or '').strip()
    return DEFECT_STATUS_VALUE.get(v, v)
# v17.9.40.1：结论码与关闭原因拆开。结论码说明“为什么结束”，关闭原因只分三类派生。
# 解决时必选的结论码（对齐禅道 7 类 + 转需求，口径可统计）
DEFECT_RESOLUTION = ['已解决', '设计如此', '重复缺陷', '外部原因', '无法重现', '延期处理', '不予解决', '转需求']
# 有效缺陷：真正改了 或 明确排期
DEFECT_RESOLUTION_VALID = ['已解决', '延期处理']
# 关闭原因只有三类，具体理由看结论码
DEFECT_CLOSE_REASON = ['验证通过', '转出', '结论关闭']
# 旧版关闭原因（17.9.40.0 及以前）→ 新的三类，升级时自动收敛
DEFECT_CLOSE_REASON_LEGACY = {'验证通过': '验证通过', '转需求': '转出', '转任务': '转出',
                              '重复关闭': '结论关闭', '不予解决': '结论关闭'}
# 非修复类关闭（允许批量）：这些结论不走验证
DEFECT_CLOSE_NONFIX = ['设计如此', '重复缺陷', '外部原因', '无法重现', '延期处理', '不予解决']
# v17.11.0.2：没有解决记录、但确认已经修好，也允许直接收尾。它不算“非修复类结论”，
# 记的是验证通过，结论码仍落标准码「已解决」，统计口径不变。
DEFECT_CLOSE_FIXED = '已修复'
DEFECT_CLOSE_CODES = [DEFECT_CLOSE_FIXED] + DEFECT_CLOSE_NONFIX
# 状态可达矩阵：状态下拉只给当前状态能去的地方，选了走对应动作，不裸改字段
# v17.9.41.0：去掉“待修复 → 待修复（确认/改派）”，转派不再等于改状态；关闭统一走“关闭缺陷”
DEFECT_NEXT = {
    '待定位': ['待修复', '挂起', '已关闭'],
    '待修复': ['修复中', '挂起', '已关闭'],
    '修复中': ['已解决', '待修复', '挂起', '已关闭'],
    '已解决': ['已关闭', '修复中', '待修复'],
    '挂起': ['待修复', '已解决', '已关闭'],
    '已关闭': ['修复中'],
}
# 目标状态 → 动作名（同一目标在不同起点含义不同）
DEFECT_STATUS_ACTION = {
    ('待定位', '待修复'): 'confirm', ('待定位', '挂起'): 'hang', ('待定位', '已关闭'): 'conclusion',
    ('待修复', '修复中'): 'start', ('待修复', '挂起'): 'hang',
    ('待修复', '已关闭'): 'close',
    ('修复中', '已解决'): 'resolve', ('修复中', '待修复'): 'back', ('修复中', '挂起'): 'hang',
    ('修复中', '已关闭'): 'close',
    ('已解决', '已关闭'): 'close', ('已解决', '修复中'): 'reopen', ('已解决', '待修复'): 'back',
    ('挂起', '待修复'): 'restore', ('挂起', '已解决'): 'resolve', ('挂起', '已关闭'): 'close',
    ('已关闭', '修复中'): 'reopen',
}
# 结论码 → 派生关闭原因
DEFECT_CLOSE_OF_RESOLUTION = {'已解决': '验证通过', '转需求': '转出', '转任务': '转出'}
DEFECT_SEVERITY = ['致命', '严重', '一般', '提示']
DEFECT_PRIORITY = ['P0', 'P1', 'P2', 'P3']
DEFECT_TYPE = ['功能', '性能', '兼容性', '安全', '文档', '其他']

TABLES = [
    ('qt_defect_events', '''CREATE TABLE IF NOT EXISTS qt_defect_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        defect_id INTEGER DEFAULT 0,
        action TEXT DEFAULT '',
        from_status TEXT DEFAULT '',
        to_status TEXT DEFAULT '',
        note TEXT DEFAULT '',
        actor TEXT DEFAULT '',
        actor_name TEXT DEFAULT '',
        created_at TEXT)'''),
    ('qt_campaigns', '''CREATE TABLE IF NOT EXISTS qt_campaigns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        product_code TEXT DEFAULT '',
        target_version TEXT DEFAULT '',
        owner TEXT DEFAULT '',
        description TEXT DEFAULT '',
        plan_release_date TEXT DEFAULT '',
        status TEXT DEFAULT 'active',
        created_by TEXT DEFAULT '',
        created_at TEXT,
        archived_at TEXT,
        updated_at TEXT)'''),
    ('qt_rounds', '''CREATE TABLE IF NOT EXISTS qt_rounds (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        description TEXT DEFAULT '',
        iteration_no INTEGER DEFAULT 0,
        version_no TEXT DEFAULT '',
        is_release INTEGER DEFAULT 0,
        start_date TEXT DEFAULT '',
        end_date TEXT DEFAULT '',
        status TEXT DEFAULT '准备中',
        conclusion TEXT DEFAULT '',
        report_url TEXT DEFAULT '',
        report_form TEXT DEFAULT '',
        created_by TEXT DEFAULT '',
        created_at TEXT,
        completed_by TEXT DEFAULT '',
        completed_at TEXT,
        updated_at TEXT,
        batch_id INTEGER DEFAULT 0,
        case_snapshot TEXT DEFAULT '')'''),
    ('qt_round_fix_defects', '''CREATE TABLE IF NOT EXISTS qt_round_fix_defects (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id INTEGER NOT NULL,
        defect_id INTEGER NOT NULL,
        note TEXT DEFAULT '',
        created_at TEXT,
        UNIQUE(round_id, defect_id))'''),
    ('qt_requirements', '''CREATE TABLE IF NOT EXISTS qt_requirements (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER NOT NULL,
        code TEXT DEFAULT '',
        title TEXT NOT NULL,
        description TEXT DEFAULT '',
        priority TEXT DEFAULT '中',
        req_type TEXT DEFAULT '',
        source TEXT DEFAULT '',
        system_type TEXT DEFAULT '',
        module TEXT DEFAULT '',
        developer TEXT DEFAULT '',
        tester TEXT DEFAULT '',
        acceptance TEXT DEFAULT '',
        dev_plan TEXT DEFAULT '',
        change_scope TEXT DEFAULT '',
        demand_no TEXT DEFAULT '',
        demand_id INTEGER DEFAULT 0,
        deleted_at TEXT,
        deleted_by TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT)'''),
    ('qt_points', '''CREATE TABLE IF NOT EXISTS qt_points (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER NOT NULL,
        code TEXT DEFAULT '',
        requirement_id INTEGER DEFAULT 0,
        title TEXT NOT NULL,
        design_method TEXT DEFAULT '',
        expected TEXT DEFAULT '',
        deleted_at TEXT,
        deleted_by TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT)'''),
    ('qt_code_sequences', '''CREATE TABLE IF NOT EXISTS qt_code_sequences (
        kind TEXT PRIMARY KEY,
        value INTEGER DEFAULT 0)'''),
    ('qt_cases', '''CREATE TABLE IF NOT EXISTS qt_cases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER NOT NULL,
        code TEXT DEFAULT '',
        ref_code TEXT DEFAULT '',
        title TEXT NOT NULL,
        requirement_id INTEGER DEFAULT 0,
        point_id INTEGER DEFAULT 0,
        priority TEXT DEFAULT '中',
        case_type TEXT DEFAULT '',
        test_env TEXT DEFAULT '',
        precondition TEXT DEFAULT '',
        steps TEXT DEFAULT '',
        expected TEXT DEFAULT '',
        design_method TEXT DEFAULT '',
        design_status TEXT DEFAULT 'draft',
        demand_no TEXT DEFAULT '',
        demand_id INTEGER DEFAULT 0,
        review_status TEXT DEFAULT 'draft',
        final_reviewed_at TEXT,
        deleted_at TEXT,
        deleted_by TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT)'''),
    ('qt_case_reviewers', '''CREATE TABLE IF NOT EXISTS qt_case_reviewers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        case_id INTEGER NOT NULL,
        reviewer TEXT DEFAULT '',
        decision TEXT DEFAULT 'pending',
        remark TEXT DEFAULT '',
        reviewed_at TEXT,
        created_at TEXT)'''),
    ('qt_case_review_logs', '''CREATE TABLE IF NOT EXISTS qt_case_review_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        case_id INTEGER NOT NULL,
        action TEXT DEFAULT '',
        operator TEXT DEFAULT '',
        remark TEXT DEFAULT '',
        created_at TEXT)'''),
    ('qt_iter_reqs', '''CREATE TABLE IF NOT EXISTS qt_iter_reqs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id INTEGER NOT NULL,
        requirement_id INTEGER NOT NULL,
        covered INTEGER DEFAULT 1,
        updated_at TEXT,
        UNIQUE(round_id, requirement_id))'''),
    ('qt_iter_cases', '''CREATE TABLE IF NOT EXISTS qt_iter_cases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id INTEGER NOT NULL,
        case_id INTEGER NOT NULL,
        created_at TEXT,
        UNIQUE(round_id, case_id))'''),
    ('qt_iter_exclusions', '''CREATE TABLE IF NOT EXISTS qt_iter_exclusions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id INTEGER NOT NULL,
        case_id INTEGER NOT NULL,
        created_at TEXT,
        UNIQUE(round_id, case_id))'''),
    ('qt_executions', '''CREATE TABLE IF NOT EXISTS qt_executions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id INTEGER NOT NULL,
        case_id INTEGER NOT NULL,
        result TEXT DEFAULT 'notrun',
        actual TEXT DEFAULT '',
        executor TEXT DEFAULT '',
        exec_date TEXT DEFAULT '',
        bug_no TEXT DEFAULT '',
        defect_status TEXT DEFAULT '待修复',
        remark TEXT DEFAULT '',
        updated_at TEXT,
        UNIQUE(round_id, case_id))'''),
    ('qt_exec_attachments', '''CREATE TABLE IF NOT EXISTS qt_exec_attachments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        exec_id INTEGER NOT NULL,
        file_name TEXT DEFAULT '',
        original_name TEXT DEFAULT '',
        stored_name TEXT DEFAULT '',
        size INTEGER DEFAULT 0,
        created_at TEXT)'''),
    ('qt_transfers', '''CREATE TABLE IF NOT EXISTS qt_transfers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id INTEGER NOT NULL UNIQUE,
        software_version TEXT DEFAULT '',
        hw_sn TEXT DEFAULT '',
        download_url TEXT DEFAULT '',
        product_manager TEXT DEFAULT '',
        test_manager TEXT DEFAULT '',
        new_features TEXT DEFAULT '',
        new_feature_req_ids TEXT DEFAULT '',
        regression_defects TEXT DEFAULT '',
        regression_defect_nos TEXT DEFAULT '',
        basic_features TEXT DEFAULT '',
        basic_feature_req_ids TEXT DEFAULT '',
        focus_points TEXT DEFAULT '',
        sections_json TEXT DEFAULT '',
        new_feature_note TEXT DEFAULT '',
        regression_note TEXT DEFAULT '',
        dev_confirm_json TEXT DEFAULT '',
        dev_approvers TEXT DEFAULT '',
        wf_instance_id TEXT DEFAULT '',
        wf_started_at TEXT DEFAULT '',
        updated_by TEXT DEFAULT '',
        updated_at TEXT)'''),
    ('qt_modules', '''CREATE TABLE IF NOT EXISTS qt_modules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        product_code TEXT DEFAULT '',
        status TEXT DEFAULT 'active',
        sort INTEGER DEFAULT 0,
        created_by TEXT DEFAULT '',
        approved_by TEXT DEFAULT '',
        created_at TEXT,
        approved_at TEXT,
        UNIQUE(name, product_code))'''),
    ('qt_req_case_links', '''CREATE TABLE IF NOT EXISTS qt_req_case_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        requirement_id INTEGER NOT NULL,
        case_id INTEGER NOT NULL,
        link_source TEXT DEFAULT 'design',
        content_hash TEXT DEFAULT '',
        created_by TEXT DEFAULT '',
        created_at TEXT,
        deleted_at TEXT,
        UNIQUE(requirement_id, case_id))'''),
    ('qt_case_suites', '''CREATE TABLE IF NOT EXISTS qt_case_suites (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT DEFAULT '',
        name TEXT NOT NULL,
        product_code TEXT DEFAULT '',
        module TEXT DEFAULT '',
        owner TEXT DEFAULT '',
        description TEXT DEFAULT '',
        status TEXT DEFAULT 'active',
        created_at TEXT,
        updated_at TEXT)'''),
    ('qt_case_suite_items', '''CREATE TABLE IF NOT EXISTS qt_case_suite_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        suite_id INTEGER NOT NULL,
        case_id INTEGER NOT NULL,
        seq INTEGER DEFAULT 0,
        created_at TEXT,
        UNIQUE(suite_id, case_id))'''),
    ('qt_transfer_changes', '''CREATE TABLE IF NOT EXISTS qt_transfer_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        transfer_id INTEGER NOT NULL,
        field TEXT DEFAULT '',
        old_value TEXT DEFAULT '',
        new_value TEXT DEFAULT '',
        reason TEXT DEFAULT '',
        operator TEXT DEFAULT '',
        created_at TEXT)'''),
    ('qt_reports', '''CREATE TABLE IF NOT EXISTS qt_reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id INTEGER NOT NULL,
        title TEXT DEFAULT '',
        url TEXT DEFAULT '',
        uploaded_by TEXT DEFAULT '',
        uploaded_at TEXT)'''),
    ('qt_release_note_drafts', '''CREATE TABLE IF NOT EXISTS qt_release_note_drafts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER NOT NULL UNIQUE,
        version_type TEXT DEFAULT '正式版',
        release_scope TEXT DEFAULT '全量用户',
        overview TEXT DEFAULT '',
        incompatibles TEXT DEFAULT '',
        upgrade_notes TEXT DEFAULT '',
        support_info TEXT DEFAULT '',
        updated_by TEXT DEFAULT '',
        updated_at TEXT)'''),
    ('qt_defects', '''CREATE TABLE IF NOT EXISTS qt_defects (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER DEFAULT 0,
        round_id INTEGER DEFAULT 0,
        requirement_id INTEGER DEFAULT 0,
        case_id INTEGER DEFAULT 0,
        point_id INTEGER DEFAULT 0,
        bug_no TEXT DEFAULT '',
        description TEXT DEFAULT '',
        zentao_url TEXT DEFAULT '',
        status TEXT DEFAULT '待修复',
        exec_id INTEGER DEFAULT 0,
        severity TEXT DEFAULT '一般',
        priority TEXT DEFAULT 'P2',
        defect_type TEXT DEFAULT '功能',
        assignee TEXT DEFAULT '',
        environment TEXT DEFAULT '',
        found_version TEXT DEFAULT '',
        reproduce_steps TEXT DEFAULT '',
        expected_result TEXT DEFAULT '',
        actual_result TEXT DEFAULT '',
        resolution TEXT DEFAULT '',
        created_by TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT)'''),
    # v17.9.54.0 独立测试：记录“这条缺陷纳入本次独立验证”，不改缺陷原来的任务归属
    ('qt_task_defect_links', '''CREATE TABLE IF NOT EXISTS qt_task_defect_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER NOT NULL,
        round_id INTEGER NOT NULL DEFAULT 0,
        defect_id INTEGER NOT NULL,
        bug_no TEXT DEFAULT '',
        purpose TEXT DEFAULT '复验',
        result TEXT DEFAULT '',
        note TEXT DEFAULT '',
        exec_case_id INTEGER DEFAULT 0,
        created_by TEXT DEFAULT '',
        created_at TEXT,
        verified_at TEXT,
        UNIQUE(round_id, defect_id))'''),
    ('qt_defect_mutes', '''CREATE TABLE IF NOT EXISTS qt_defect_mutes (
        exec_id INTEGER PRIMARY KEY,
        created_by TEXT DEFAULT '',
        created_at TEXT)'''),
    ('qt_defect_mute_rules', '''CREATE TABLE IF NOT EXISTS qt_defect_mute_rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER NOT NULL,
        description TEXT NOT NULL,
        round_id INTEGER DEFAULT 0,
        created_by TEXT DEFAULT '',
        created_at TEXT,
        UNIQUE(campaign_id, description))'''),
    ('qt_campaign_reports', '''CREATE TABLE IF NOT EXISTS qt_campaign_reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER NOT NULL,
        title TEXT DEFAULT '',
        file_name TEXT DEFAULT '',
        stored_name TEXT DEFAULT '',
        artifact_id INTEGER DEFAULT 0,
        size INTEGER DEFAULT 0,
        generated_by TEXT DEFAULT '',
        generated_at TEXT)'''),
    ('qt_release_notes', '''CREATE TABLE IF NOT EXISTS qt_release_notes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER NOT NULL,
        title TEXT DEFAULT '',
        file_name TEXT DEFAULT '',
        stored_name TEXT DEFAULT '',
        artifact_id INTEGER DEFAULT 0,
        size INTEGER DEFAULT 0,
        generated_by TEXT DEFAULT '',
        generated_at TEXT)'''),
    ('qt_legacy_map', '''CREATE TABLE IF NOT EXISTS qt_legacy_map (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_db TEXT DEFAULT '',
        source_table TEXT DEFAULT '',
        legacy_id TEXT DEFAULT '',
        target_table TEXT DEFAULT '',
        target_id INTEGER DEFAULT 0,
        created_at TEXT,
        UNIQUE(source_db, source_table, legacy_id))'''),
    ('qt_members', '''CREATE TABLE IF NOT EXISTS qt_members (
        username TEXT PRIMARY KEY,
        display_name TEXT DEFAULT '',
        qt_role TEXT DEFAULT 'user',
        library_editor INTEGER DEFAULT 0,
        updated_at TEXT)'''),
    ('qt_library_audit', '''CREATE TABLE IF NOT EXISTS qt_library_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_type TEXT DEFAULT '',
        item_id INTEGER DEFAULT 0,
        action TEXT DEFAULT '',
        before_json TEXT DEFAULT '',
        after_json TEXT DEFAULT '',
        operator TEXT DEFAULT '',
        operator_name TEXT DEFAULT '',
        ip TEXT DEFAULT '',
        reason TEXT DEFAULT '',
        prev_hash TEXT DEFAULT '',
        record_hash TEXT DEFAULT '',
        created_at TEXT,
        UNIQUE(record_hash))'''),
    ('qt_settings', '''CREATE TABLE IF NOT EXISTS qt_settings (
        key TEXT PRIMARY KEY,
        value TEXT DEFAULT '')'''),
    ('qt_transfer_bundles', '''CREATE TABLE IF NOT EXISTS qt_transfer_bundles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bundle_no TEXT NOT NULL UNIQUE,
        campaign_id INTEGER NOT NULL,
        round_id INTEGER NOT NULL,
        version_no TEXT DEFAULT '',
        status TEXT DEFAULT '有效',
        primary_artifact_id INTEGER DEFAULT 0,
        external_link TEXT DEFAULT '',
        external_note TEXT DEFAULT '',
        note TEXT DEFAULT '',
        created_by TEXT DEFAULT '',
        created_at TEXT,
        superseded_at TEXT,
        superseded_by INTEGER DEFAULT 0)'''),
    ('qt_artifacts', '''CREATE TABLE IF NOT EXISTS qt_artifacts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER NOT NULL,
        round_id INTEGER DEFAULT 0,
        bundle_id INTEGER DEFAULT 0,
        category TEXT DEFAULT '发布版本包',
        title TEXT DEFAULT '',
        file_name TEXT DEFAULT '',
        stored_name TEXT DEFAULT '',
        size INTEGER DEFAULT 0,
        sha256 TEXT DEFAULT '',
        is_primary INTEGER DEFAULT 0,
        file_role TEXT DEFAULT '',
        note TEXT DEFAULT '',
        uploaded_by TEXT DEFAULT '',
        uploaded_at TEXT)'''),
    ('qt_feedbacks', '''CREATE TABLE IF NOT EXISTS qt_feedbacks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER DEFAULT 0,
        round_id INTEGER DEFAULT 0,
        category TEXT DEFAULT '使用问题',
        content TEXT DEFAULT '',
        page_path TEXT DEFAULT '',
        contact TEXT DEFAULT '',
        status TEXT DEFAULT '待处理',
        reply TEXT DEFAULT '',
        created_by TEXT DEFAULT '',
        replied_by TEXT DEFAULT '',
        replied_at TEXT,
        created_at TEXT,
        updated_at TEXT)'''),
    ('qt_migrations', '''CREATE TABLE IF NOT EXISTS qt_migrations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT DEFAULT '',
        stats TEXT DEFAULT '',
        created_at TEXT)'''),
]

# dt_* 平台契约表所需补充列（老库可能没有）
DT_EXTRA = {
    # v17.11.4.7：复验结论按轮次留痕。原来只存在缺陷上，同一缺陷在两个轮次复验会互相
    # 覆盖、关闭后还会被执行页过滤掉。这里只在「轮次↔缺陷」关联行上追加 4 个带默认值的列，
    # 既有列、索引、表名一个不动，老库启动自动补列，旧数据不用迁移。
    'qt_task_defect_links': [('retest_result', 'TEXT DEFAULT ""'), ('retest_note', 'TEXT DEFAULT ""'),
                             ('retest_by', 'TEXT DEFAULT ""'), ('retest_at', 'TEXT DEFAULT ""')],
    'qt_defects': [('bug_no', 'TEXT DEFAULT ""'),
                   ('found_round', 'INTEGER DEFAULT 0'), ('verified_round', 'INTEGER DEFAULT 0'),
                   ('verified_by', 'TEXT DEFAULT ""'), ('verified_by_name', 'TEXT DEFAULT ""'), ('verified_at', 'TEXT DEFAULT ""'),
                   ('reopen_count', 'INTEGER DEFAULT 0'),
                   ('severity', 'TEXT DEFAULT "一般"'), ('priority', 'TEXT DEFAULT "P2"'),
                   ('defect_type', 'TEXT DEFAULT "功能"'), ('assignee', 'TEXT DEFAULT ""'),
                   ('environment', 'TEXT DEFAULT ""'), ('found_version', 'TEXT DEFAULT ""'),
                   ('reproduce_steps', 'TEXT DEFAULT ""'), ('expected_result', 'TEXT DEFAULT ""'),
                   ('actual_result', 'TEXT DEFAULT ""'), ('resolution', 'TEXT DEFAULT ""'),
                   # v17.9.40.0 缺陷流转留痕：解决方案码 + 解决版本 + 解决人/时间 + 关闭原因
                   ('resolution_code', 'TEXT DEFAULT ""'), ('resolved_version', 'TEXT DEFAULT ""'),
                   ('resolved_by', 'TEXT DEFAULT ""'), ('resolved_by_name', 'TEXT DEFAULT ""'),
                   ('resolved_at', 'TEXT DEFAULT ""'), ('closed_reason', 'TEXT DEFAULT ""'),
                   ('reopen_reason', 'TEXT DEFAULT ""'),
                   # v17.9.40.1 缺陷对齐禅道：独立标题、禅道原单号、指派时间、确认留痕
                   ('title', 'TEXT DEFAULT ""'), ('zentao_id', 'TEXT DEFAULT ""'),
                   ('assigned_at', 'TEXT DEFAULT ""'), ('confirmed_at', 'TEXT DEFAULT ""'),
                   ('confirmed_by', 'TEXT DEFAULT ""'),
                   # v17.9.41.0 谁负责验证：提交解决时按任务负责人/提报人自动落下来，
                   # 验证关闭与工作台“验证缺陷”待办都认这个字段
                   ('verifier', 'TEXT DEFAULT ""'), ('verifier_name', 'TEXT DEFAULT ""'),
                   ('ready_at', 'TEXT DEFAULT ""'),
                   # v17.11.8.0 缺陷产品归属：原来只有任务/用例上有产品，缺陷自己没存，
                   # 独立登记的缺陷（线上/现场/客诉）谁也说不清属于哪个产品。加一个可选列，
                   # 默认空；老数据按「任务 → 用例」自动反推显示，不需要迁移。
                   ('product_code', 'TEXT DEFAULT ""')],
    # v17.9.40.1 事件表补两列：区分系统动作与人工备注，并记下执行人角色
    'qt_defect_events': [('kind', 'TEXT DEFAULT "system"'), ('actor_role', 'TEXT DEFAULT ""'),
                         ('field', 'TEXT DEFAULT ""'), ('old_value', 'TEXT DEFAULT ""'),
                         ('new_value', 'TEXT DEFAULT ""'),
                         # v17.9.41.0 每一步都能带图/带附件：JSON 数组 [{name, stored, size}]
                         ('attachments', 'TEXT DEFAULT ""')],
    'qt_requirements': [('dev_plan', 'TEXT DEFAULT ""'), ('change_scope', 'TEXT DEFAULT ""'),
                         ('test_scope', 'TEXT DEFAULT ""'), ('qa_test_points', 'TEXT DEFAULT ""'),
                         ('self_test_points', 'TEXT DEFAULT ""'), ('test_plan_snapshot_at', 'TEXT DEFAULT ""')],
    'qt_cases': [('design_method', 'TEXT DEFAULT ""'), ('design_status', 'TEXT DEFAULT "draft"'),
                 ('demand_no', 'TEXT DEFAULT ""'), ('demand_id', 'INTEGER DEFAULT 0'),
                 ('case_kind', 'TEXT DEFAULT "requirement"'), ('product_code', 'TEXT DEFAULT ""'),
                 ('module', 'TEXT DEFAULT ""'), ('module_id', 'INTEGER DEFAULT 0'),
                 ('maintainer', 'TEXT DEFAULT ""'),
                 ('status', 'TEXT DEFAULT "active"'), ('origin', 'TEXT DEFAULT "legacy"'),
                 ('content_hash', 'TEXT DEFAULT ""'), ('last_result', 'TEXT DEFAULT ""'),
                 ('last_executed_at', 'TEXT DEFAULT ""'), ('origin_case_id', 'INTEGER DEFAULT 0')],
    'qt_campaigns': [('software_version_code', 'TEXT DEFAULT ""'), ('confirm_status', 'TEXT DEFAULT ""'),
                     # v17.9.54.0 任务来源：版本转测（默认）/ 独立测试；subject 是独立测试的被测对象说明
                     ('task_kind', 'TEXT DEFAULT "版本转测"'), ('subject', 'TEXT DEFAULT ""')],
    'qt_rounds': [('scope_mode', 'TEXT DEFAULT "全量"'), ('started_at', 'TEXT DEFAULT ""'),
                  ('closed_at', 'TEXT DEFAULT ""'), ('pure_regression', 'INTEGER DEFAULT 0'),
                  ('pure_regression_reason', 'TEXT DEFAULT ""'), ('waiver_note', 'TEXT DEFAULT ""'),
                  ('open_defects_at_complete', 'INTEGER DEFAULT 0')],
    'qt_transfers': [('software_version_code', 'TEXT DEFAULT ""'), ('confirm_status', 'TEXT DEFAULT ""'),
                     ('dev_confirm_by', 'TEXT DEFAULT ""'), ('dev_confirm_at', 'TEXT DEFAULT ""'),
                     ('test_accept_by', 'TEXT DEFAULT ""'), ('test_accept_at', 'TEXT DEFAULT ""'),
                     ('scope_snapshot', 'TEXT DEFAULT ""'), ('change_version', 'INTEGER DEFAULT 0'),
                     ('dev_confirm_json', 'TEXT DEFAULT ""'),
                     ('dev_approvers', 'TEXT DEFAULT ""'), ('wf_instance_id', 'TEXT DEFAULT ""'),
                     ('wf_started_at', 'TEXT DEFAULT ""'),
                     ('new_feature_note', 'TEXT DEFAULT ""'), ('regression_note', 'TEXT DEFAULT ""')],
    'dt_batches': [('round_id', 'INTEGER DEFAULT 0'), ('campaign_id', 'INTEGER DEFAULT 0'),
                   ('report_url', 'TEXT DEFAULT ""'), ('source', 'TEXT DEFAULT ""'),
                   ('confirm_status', 'TEXT DEFAULT ""'), ('software_version_code', 'TEXT DEFAULT ""'),
                   ('test_owner', 'TEXT DEFAULT ""')],
    'dt_items': [('requirement_id', 'INTEGER DEFAULT 0'), ('demand_no', 'TEXT DEFAULT ""'),
                 ('case_total', 'INTEGER DEFAULT 0'), ('case_pass', 'INTEGER DEFAULT 0'),
                 ('case_fail', 'INTEGER DEFAULT 0'), ('case_blocked', 'INTEGER DEFAULT 0')],
}

DT_BATCHES_DDL = '''CREATE TABLE IF NOT EXISTS dt_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no TEXT UNIQUE,
    name TEXT,
    version_no TEXT,
    product_code TEXT,
    status TEXT,
    total INTEGER DEFAULT 0,
    passed INTEGER DEFAULT 0,
    failed INTEGER DEFAULT 0,
    blocked INTEGER DEFAULT 0,
    conclusion TEXT,
    scope_json TEXT,
    created_by TEXT,
    created_at TEXT,
    completed_by TEXT,
    completed_at TEXT,
    updated_at TEXT,
    round_id INTEGER DEFAULT 0,
    campaign_id INTEGER DEFAULT 0,
    report_url TEXT DEFAULT "",
    source TEXT DEFAULT "")'''

DT_ITEMS_DDL = '''CREATE TABLE IF NOT EXISTS dt_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER,
    order_id INTEGER,
    order_no TEXT,
    title TEXT,
    version_no TEXT,
    acceptance TEXT,
    test_points TEXT,
    result TEXT,
    note TEXT,
    tested_by TEXT,
    tested_at TEXT,
    requirement_id INTEGER DEFAULT 0,
    demand_no TEXT DEFAULT "",
    case_total INTEGER DEFAULT 0,
    case_pass INTEGER DEFAULT 0,
    case_fail INTEGER DEFAULT 0,
    case_blocked INTEGER DEFAULT 0)'''


def now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def today():
    return datetime.now().strftime('%Y-%m-%d')


def db():
    """同一请求内复用连接：get_plugin_db 每次都会建目录/连接，页面逐行查询时开销极大。"""
    try:
        from flask import g, has_app_context
        if has_app_context():
            con = getattr(g, '_qt_db_con', None)
            if con is None:
                con = get_plugin_db(PID)
                g._qt_db_con = con
            return con
    except Exception:
        pass
    return get_plugin_db(PID)


def ensure():
    """幂等建表：新表走平台统一入口，dt_* 保持原有契约并补列。

    首次请求可能有多个线程同时触发建表；用锁串行化并只在全部表登记完成后
    才置 _ENSURE_DONE，避免部分线程拿到半成品 _T 后在新建表上查询报
    “no such table”。建表失败时清空缓存，允许下一次请求重新自愈。
    """
    global _ENSURE_DONE
    if _ENSURE_DONE:
        return _T
    with _ENSURE_LOCK:
        if _ENSURE_DONE:
            return _T
        try:
            for logical, ddl in TABLES:
                actual = create_plugin_table(PID, logical, ddl)
                _T[logical] = actual
            _T['dt_batches'] = create_plugin_table(PID, 'dt_batches', DT_BATCHES_DDL)
            _T['dt_items'] = create_plugin_table(PID, 'dt_items', DT_ITEMS_DDL)
            _ENSURE_DONE = True
        except Exception:
            _T.clear()
            raise
    con = db()
    for name, table, cols in (
            ('idx_qt_rounds_campaign', 'qt_rounds', 'campaign_id'),
            ('idx_qt_reqs_campaign', 'qt_requirements', 'campaign_id, deleted_at'),
            ('idx_qt_points_campaign', 'qt_points', 'campaign_id, requirement_id'),
            ('idx_qt_cases_campaign', 'qt_cases', 'campaign_id, requirement_id'),
            ('idx_qt_cases_product', 'qt_cases', 'campaign_id, product_code, deleted_at'),
            ('idx_qt_cases_status', 'qt_cases', 'campaign_id, status, deleted_at'),
            ('idx_qt_exec_round', 'qt_executions', 'round_id, case_id'),
            ('idx_qt_defects_round', 'qt_defects', 'round_id, campaign_id'),
            ('idx_dt_items_batch', 'dt_items', 'batch_id'),
            ('idx_dt_batches_round', 'dt_batches', 'round_id'),
            ('idx_qt_artifacts_camp', 'qt_artifacts', 'campaign_id, round_id'),
            ('idx_qt_bundles_round', 'qt_transfer_bundles', 'round_id, status'),
            ('idx_qt_artifacts_bundle', 'qt_artifacts', 'bundle_id'),
            ('idx_qt_feedbacks_status', 'qt_feedbacks', 'status, campaign_id'),
            ('idx_qt_campaign_reports', 'qt_campaign_reports', 'campaign_id'),
            ('idx_qt_release_notes', 'qt_release_notes', 'campaign_id'),
            ('idx_qt_legacy_map', 'qt_legacy_map', 'source_db, source_table, legacy_id'),
            ('idx_qt_lib_audit_time', 'qt_library_audit', 'created_at'),
            ('idx_qt_lib_audit_item', 'qt_library_audit', 'item_type, item_id'),
            # v17.9.53.0：质量总览/统计页多表 JOIN 聚合缺索引，1600 条执行即 470ms；补上后 48ms。
            ('idx_qt_exe_round', 'qt_executions', 'round_id'),
            ('idx_qt_exe_case', 'qt_executions', 'case_id'),
            ('idx_qt_case_req', 'qt_cases', 'requirement_id'),
            ('idx_qt_round_camp', 'qt_rounds', 'campaign_id'),
            ('idx_qt_defect_round', 'qt_defects', 'round_id'),
            ('idx_qt_defect_camp', 'qt_defects', 'campaign_id')):
        try:
            con.execute('CREATE INDEX IF NOT EXISTS %s ON %s(%s)' % (name, _T[table], cols))
        except Exception:
            pass
    for logical, cols in DT_EXTRA.items():
        have = {r[1] for r in con.execute('PRAGMA table_info(%s)' % _T[logical])}
        for name, ddl in cols:
            if name not in have:
                try:
                    con.execute('ALTER TABLE %s ADD COLUMN %s %s' % (_T[logical], name, ddl))
                except Exception:
                    pass
    # v17.9.22.0：用例库编辑权改为按人授权。升级时历史成员默认保留编辑权，
    # 避免已在使用的人突然失去入口；新成员默认 0，必须由系统管理员在设置页授权。
    have = {r[1] for r in con.execute('PRAGMA table_info(%s)' % _T['qt_members'])}
    if 'library_editor' not in have:
        try:
            con.execute('ALTER TABLE %s ADD COLUMN library_editor INTEGER DEFAULT 0' % _T['qt_members'])
            con.execute('UPDATE %s SET library_editor=1 WHERE qt_role!="guest"' % _T['qt_members'])
        except Exception:
            pass
    # v17.8.3.2：缺陷记录拆分 bug_no 与人类可读描述。历史自动缺陷把编号存在 description，
    # 这里一次性迁到 bug_no，description 留给真正的现象/复现步骤。
    try:
        con.execute("UPDATE %s SET bug_no=description, description='' "
                    "WHERE COALESCE(bug_no,'')='' AND COALESCE(description,'')<>'' AND created_by='自动'" % _T['qt_defects'])
    except Exception:
        pass
    # v17.9.40.0：缺陷状态收敛（旧 7 态 → 新 5 态 + 挂起），把历史数据一次映射到位
    try:
        con.execute("UPDATE %s SET status='已解决' WHERE status='待验证'" % _T['qt_defects'])
        con.execute("UPDATE %s SET status='修复中', reopen_count=COALESCE(reopen_count,0)+1 "
                    "WHERE status='重新打开'" % _T['qt_defects'])
        # 老的“已解决/已关闭”补一条解决方案码，避免统计里出现空解决方案
        con.execute("UPDATE %s SET resolution_code='已解决' WHERE status IN ('已解决','已关闭') "
                    "AND COALESCE(resolution_code,'')=''" % _T['qt_defects'])
        con.execute("UPDATE %s SET closed_reason='验证通过' WHERE status='已关闭' "
                    "AND COALESCE(closed_reason,'')=''" % _T['qt_defects'])
        # v17.9.40.1：关闭原因从 5 个收敛为 3 类（验证通过 / 转出 / 结论关闭），
        # 具体理由留在 resolution_code，避免“不予解决”既是方案又是原因。
        for old, new in DEFECT_CLOSE_REASON_LEGACY.items():
            con.execute('UPDATE %s SET closed_reason=? WHERE closed_reason=?' % _T['qt_defects'],
                        (new, old))
        # 老缺陷没有独立标题：用描述首个非空行补，保证列表与导出不空着
        try:
            rows = con.execute("SELECT id, description FROM %s WHERE COALESCE(title,'')='' "
                               "AND COALESCE(description,'')<>''" % _T['qt_defects']).fetchall()
            for r in rows:
                first = ''
                for line in (r[1] or '').replace('\r', '\n').split('\n'):
                    if line.strip():
                        first = line.strip()
                        break
                con.execute('UPDATE %s SET title=? WHERE id=?' % _T['qt_defects'],
                            (first[:120], r[0]))
        except Exception:
            pass
    except Exception:
        pass
    # v17.9.41.0：取消“待定位/接单”这一步，待定位并入待修复；老事件的起止状态一起收敛，
        # 否则详情里会出现界面上已经没有的状态名。
    try:
        con.execute("UPDATE %s SET status='待修复' WHERE status='待定位'" % _T['qt_defects'])
        con.execute("UPDATE %s SET from_status='待修复' WHERE from_status='待定位'" % _T['qt_defect_events'])
        con.execute("UPDATE %s SET to_status='待修复' WHERE to_status='待定位'" % _T['qt_defect_events'])
        # 待验证的缺陷补一个验证人：默认给提报人（多数是测试），没有就留给处理人的同事自己选
        con.execute("UPDATE %s SET verifier=created_by, verifier_name=created_by "
                    "WHERE status='已解决' AND COALESCE(verifier,'')='' AND COALESCE(created_by,'')<>''"
                    % _T['qt_defects'])
    except Exception:
        pass
    # 已完成迭代冻结用例集：完成后新增用例不得倒灌进历史迭代
    have = {r[1] for r in con.execute('PRAGMA table_info(%s)' % _T['qt_rounds'])}
    for name, ddl in (('case_snapshot', 'TEXT DEFAULT ""'), ('report_form', 'TEXT DEFAULT ""')):
        if name not in have:
            try:
                con.execute('ALTER TABLE %s ADD COLUMN %s %s' % (_T['qt_rounds'], name, ddl))
            except Exception:
                pass
    have = {r[1] for r in con.execute('PRAGMA table_info(%s)' % _T['qt_transfers'])}
    for name, ddl in (('sections_json', 'TEXT DEFAULT ""'), ('bundle_id', 'INTEGER DEFAULT 0')):
        if name not in have:
            try:
                con.execute('ALTER TABLE %s ADD COLUMN %s %s' % (_T['qt_transfers'], name, ddl))
            except Exception:
                pass
    # v17.9.54.3：缺陷复验（执行页只记复验结果，不生成验证用例、不改缺陷状态）
    have = {r[1] for r in con.execute('PRAGMA table_info(%s)' % _T['qt_defects'])}
    for name, ddl in (('retest_result', 'TEXT DEFAULT ""'), ('retest_note', 'TEXT DEFAULT ""'),
                      ('retest_by', 'TEXT DEFAULT ""'), ('retest_at', 'TEXT DEFAULT ""')):
        if name not in have:
            try:
                con.execute('ALTER TABLE %s ADD COLUMN %s %s' % (_T['qt_defects'], name, ddl))
            except Exception:
                pass
    have = {r[1] for r in con.execute('PRAGMA table_info(%s)' % _T['qt_artifacts'])}
    for name, ddl in (('bundle_id', 'INTEGER DEFAULT 0'), ('sha256', 'TEXT DEFAULT ""'),
                      ('is_primary', 'INTEGER DEFAULT 0'), ('file_role', 'TEXT DEFAULT ""')):
        if name not in have:
            try:
                con.execute('ALTER TABLE %s ADD COLUMN %s %s' % (_T['qt_artifacts'], name, ddl))
            except Exception:
                pass
    # v17.8.9.0：转测双确认与软件版本编号。历史转测单默认视为已接收，避免卡住存量任务。
    try:
        con.execute("UPDATE %s SET confirm_status='已接收' WHERE COALESCE(confirm_status,'')='' "
                    "AND COALESCE(software_version_code,'')=''" % _T['qt_transfers'])
        con.execute("UPDATE %s SET dev_confirm_by=COALESCE(NULLIF(dev_confirm_by,''),'系统迁移'), "
                    "test_accept_by=COALESCE(NULLIF(test_accept_by,''),'系统迁移') "
                    "WHERE COALESCE(confirm_status,'')='已接收'" % _T['qt_transfers'])
        con.execute("UPDATE %s SET confirm_status='已接收' WHERE COALESCE(confirm_status,'')=''" % _T['dt_batches'])
        con.execute("UPDATE %s SET origin='legacy' WHERE COALESCE(origin,'')=''" % _T['qt_cases'])
        try:
            con.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_qt_swcode ON %s(software_version_code) "
                        "WHERE COALESCE(software_version_code,'')<>''" % _T['qt_transfers'])
        except Exception:
            # 历史库可能已有重复编号：保留应用层校验，不阻断其它索引补建。
            pass
        con.execute('CREATE INDEX IF NOT EXISTS idx_qt_req_links ON %s(requirement_id, case_id)'
                    % _T['qt_req_case_links'])
        con.execute('CREATE INDEX IF NOT EXISTS idx_qt_suite_items ON %s(suite_id, case_id)'
                    % _T['qt_case_suite_items'])
        con.execute('CREATE INDEX IF NOT EXISTS idx_qt_transfer_changes ON %s(transfer_id)'
                    % _T['qt_transfer_changes'])
    except Exception:
        pass
    # v17.9.54.5：部门测试成员角色归一（旧五档 → admin/user/guest）。
    # 迁移/升级过来的库直接沿用 v17.8 之前的 manager/tester/developer/viewer，
    # 权限判断只认新三档，旧值会让整批老账号在插件里变成“访客”，连新建测试任务都被拦。
    # 这里一次性把库里旧值改写成新值，保证设置页显示与实际权限一致。
    try:
        con.execute("UPDATE %s SET qt_role='user' "
                    "WHERE qt_role IN ('manager','tester','developer','member')" % _T['qt_members'])
        con.execute("UPDATE %s SET qt_role='guest' WHERE qt_role='viewer'" % _T['qt_members'])
        con.execute("UPDATE %s SET qt_role='user' WHERE COALESCE(qt_role,'')=''" % _T['qt_members'])
    except Exception:
        pass

    # 演示/历史数据里存在“方案没评审、测试方案没锁定，用例却已 locked”的脏数据，
    # 会让待评审工单提前显示锁定用例。这里只重置挂在具体需求上的脏状态，不动公共基础库（demand_no 为空）。
    try:
        dcon = get_plugin_db('demand_order')
        rows = dcon.execute('SELECT no, test_plan_locked_at FROM demand_order_orders').fetchall()
        locked_nos = {(r['no'] or '').strip() for r in rows
                      if (r['test_plan_locked_at'] or '').strip()}
        dirty = con.execute(
            "SELECT DISTINCT demand_no FROM %s WHERE design_status='locked' "
            "AND COALESCE(demand_no,'')<>''" % _T['qt_cases']).fetchall()
        dirty_nos = [(r[0] or '').strip() for r in dirty if (r[0] or '').strip() not in locked_nos]
        for no in dirty_nos:
            con.execute("UPDATE %s SET design_status='draft', review_status='draft', "
                        "final_reviewed_at=NULL WHERE demand_no=? AND design_status='locked'"
                        % _T['qt_cases'], (no,))
    except Exception:
        pass
    con.commit()
    try:
        _migrate_case_model()
    except Exception:
        pass
    # 新库至少有一个兜底模块，避免第一次新增用例时无模块可选。
    try:
        if not one('SELECT 1 FROM %s LIMIT 1' % t('qt_modules')):
            ensure_module('未分模块', actor='system', approved_by='system')
    except Exception:
        pass
    return _T


def t(logical):
    if not _T:
        ensure()
    return _T.get(logical, logical)


# ---------------- 基础查询 ----------------
def q(sql, args=()):
    return [dict(r) for r in db().execute(sql, args).fetchall()]


def one(sql, args=()):
    r = db().execute(sql, args).fetchone()
    return dict(r) if r else None


def scalar(sql, args=(), default=0):
    r = db().execute(sql, args).fetchone()
    return r[0] if r and r[0] is not None else default


def run(sql, args=()):
    con = db()
    cur = con.execute(sql, args)
    con.commit()
    # v17.11.6.0：任何写操作都清掉本请求的只读缓存，避免“改完还读旧值”。
    memo_clear()
    return cur.lastrowid


# ---------------- 请求内只读缓存（v17.11.6.0 性能） ----------------
# 转测单页原来一个请求内把同一批只读结果重复查了 29 次（transfer_of）、
# 范围/用例/统计各重复 10 余次，155 条 SQL 里约 2/3 是重复点查。
# 现场机器单条查询 1~2ms，重复就是几百毫秒的白等。这里按请求缓存只读结果，
# 有写操作立刻失效，只在同一请求内复用，不跨请求、不跨用户。
def memo(key, fn):
    try:
        from flask import g, has_request_context
        if has_request_context():
            store = getattr(g, '_qt_memo', None)
            if store is None:
                store = {}
                g._qt_memo = store
            if key in store:
                return store[key]
            val = fn()
            store[key] = val
            return val
    except Exception:
        pass
    return fn()


def memo_clear():
    try:
        from flask import g, has_request_context
        if has_request_context():
            g._qt_memo = {}
    except Exception:
        pass


def jloads(raw, default):
    try:
        v = json.loads(raw or '')
        return v if isinstance(v, (list, dict)) else default
    except Exception:
        return default


def tname(kind):
    return {'requirement': 'qt_requirements', 'point': 'qt_points',
            'case': 'qt_cases', 'baseline': 'qt_cases'}.get(kind, kind)


def next_code(kind):
    """全库递增业务编号：REQ-001 / TP-001 / TC-001 / BC-001。

    通过独立序列表 + 进程内锁分配编号，杜绝并发新增时 select max 后同时插入
    导致重复编号。序列表首次使用时从现有最大编号初始化，已有重复编号不会
    影响后续新编号的唯一性。
    """
    prefix = {'requirement': 'REQ', 'point': 'TP', 'case': 'TC', 'baseline': 'BC'}[kind]
    ensure()
    seq_table = t('qt_code_sequences')
    table = tname(kind)
    with _CODE_LOCK:
        con = db()
        row = con.execute('SELECT value FROM %s WHERE kind=?' % seq_table, (kind,)).fetchone()
        if row is None:
            mx = 0
            rows = con.execute('SELECT code FROM %s WHERE code LIKE ?' % table, (prefix + '-%',)).fetchall()
            for (c,) in rows:
                tail = (c or '')[len(prefix) + 1:]
                if tail.isdigit():
                    mx = max(mx, int(tail))
            value = mx + 1
            con.execute('INSERT OR REPLACE INTO %s(kind,value) VALUES (?,?)' % seq_table, (kind, value))
        else:
            value = int(row[0] or 0) + 1
            con.execute('UPDATE %s SET value=? WHERE kind=?' % seq_table, (value, kind))
        con.commit()
    return '%s-%03d' % (prefix, value)


def normalize_version(v):
    v = (v or '').strip()
    return re.sub(r'^[Vv](?=\d)', '', v)


# ---------------- 权限 ----------------
def me():
    from flask import session
    return (session.get('username') or '').strip()


def my_name():
    from flask import session
    return (session.get('display_name') or session.get('user_name') or me()).strip()


def platform_role():
    # v17.11.2.0：角色读取收敛到 app/perms.py
    return perms.role()


def is_admin():
    return perms.is_admin()


def is_platform_admin():
    """删除测试任务属于平台管理员的纠错权限，普通管理员不参与。"""
    return perms.is_platform_admin()


_QT_ROLE_ALIASES = {'manager': 'user', 'tester': 'user', 'developer': 'user', 'member': 'user',
                    'viewer': 'guest', 'guest': 'guest', 'user': 'user', 'admin': 'admin'}


def normalize_qt_role(value):
    """把 qt_members 里的历史角色值收敛成 admin/user/guest 三档。

    v17.9.54.5：v17.8 之前的部门测试成员角色是 admin/manager/tester/developer/viewer 五档，
    升级后权限判断只认 admin/user/guest；旧值会让老账号在插件里整体按“访客”处理
    （连新建测试任务都被拦成“当前账号是访客”）。空值仍按成员处理，未知值按访客处理，
    避免把没见过的角色误判成可编辑。
    """
    raw = (value or '').strip()
    if not raw:
        return 'user'
    return _QT_ROLE_ALIASES.get(raw.lower(), 'guest')


def role():
    if is_admin():
        return 'admin'
    row = one('SELECT qt_role FROM %s WHERE username=?' % t('qt_members'), (me(),))
    return normalize_qt_role((row or {}).get('qt_role'))


def can_view():
    return bool(me()) and role() in ('admin', 'user', 'guest')


def library_editor():
    """用例库维护权：管理员始终有；普通成员需在设置页被明确授权。"""
    if is_admin():
        return True
    row = one('SELECT qt_role, library_editor FROM %s WHERE username=?' % t('qt_members'), (me(),))
    if not row:
        return False
    return normalize_qt_role(row.get('qt_role')) == 'user' and int(row.get('library_editor') or 0) == 1


def can_edit_library():
    """共享资产库编辑权：管理员，或被授权的用例库维护人；访客只读。"""
    return library_editor()


def can_register_defect():
    """登记缺陷权：所有内部账号都能提缺陷，不再跟“用例库编辑权”绑一起。

    研发联调、产品验收、现场支持的同事发现问题都应该能自己登记，不再只能
    转给测试代录；改状态、删缺陷、改用例库仍然按各自的权限走。
    访客（只读账号）不能登记。
    """
    return role() in ('admin', 'user')


def can_edit(campaign=None, round_row=None):
    """任务编辑权；传入 round_row 时把「迭代创建人」也算进来。"""
    r = role()
    if campaign and campaign.get('status') == 'archived':
        return False
    if r == 'admin':
        return True
    if r != 'user':
        return False
    if round_row is not None and not campaign:
        campaign = one('SELECT * FROM %s WHERE id=?' % t('qt_campaigns'), (round_row['campaign_id'],))
    mine = {me(), my_name()}
    if round_row is not None and round_row.get('created_by') in mine:
        return True
    if not campaign:
        return True
    return (campaign.get('created_by') in mine) or (campaign.get('owner') in mine)


def can_edit_round(round_row):
    if not round_row:
        return False
    campaign = one('SELECT * FROM %s WHERE id=?' % t('qt_campaigns'), (round_row['campaign_id'],))
    return can_edit(campaign, round_row=round_row)


def task_requirement_ids(cid):
    """任务资产口径：任务自建需求 + 各迭代转测单/手工引用到的共享需求。"""
    ids = {x['id'] for x in q('SELECT id FROM %s WHERE campaign_id=? AND deleted_at IS NULL'
                              % t('qt_requirements'), (cid,))}
    for r in q('SELECT id FROM %s WHERE campaign_id=?' % t('qt_rounds'), (cid,)):
        ids |= scope_requirement_ids(r['id'])
    return ids


def task_case_ids(cid):
    ids = {x['id'] for x in q('SELECT id FROM %s WHERE campaign_id=? AND deleted_at IS NULL'
                              % t('qt_cases'), (cid,))}
    for r in q('SELECT id FROM %s WHERE campaign_id=?' % t('qt_rounds'), (cid,)):
        ids |= effective_case_ids(r['id'])
    return ids


def task_requirements(cid):
    ids = task_requirement_ids(cid)
    if not ids:
        return []
    marks = ','.join('?' * len(ids))
    return q('SELECT * FROM %s WHERE deleted_at IS NULL AND id IN (%s) ORDER BY id'
             % (t('qt_requirements'), marks), tuple(ids))


def task_points(cid):
    ids = task_requirement_ids(cid)
    own = 'campaign_id=?'
    if not ids:
        return q('SELECT * FROM %s WHERE deleted_at IS NULL AND campaign_id=? ORDER BY requirement_id, id'
                 % t('qt_points'), (cid,))
    marks = ','.join('?' * len(ids))
    return q('SELECT * FROM %s WHERE deleted_at IS NULL AND (campaign_id=? OR requirement_id IN (%s)) '
             'ORDER BY requirement_id, id' % (t('qt_points'), marks), (cid,) + tuple(ids))


def task_cases(cid):
    ids = task_case_ids(cid)
    if not ids:
        return []
    marks = ','.join('?' * len(ids))
    return q('SELECT * FROM %s WHERE deleted_at IS NULL AND id IN (%s) ORDER BY requirement_id, id'
             % (t('qt_cases'), marks), tuple(ids))


def members():
    out = q('SELECT * FROM %s ORDER BY CASE qt_role WHEN "admin" THEN 0 WHEN "user" THEN 1 ELSE 2 END, username'
            % t('qt_members'))
    return out


def upsert_member(username, display_name, qt_role, library_editor=None):
    row = one('SELECT * FROM %s WHERE username=?' % t('qt_members'), (username,))
    if library_editor is None:
        library_editor = 1 if (qt_role == 'admin') else int((row or {}).get('library_editor') or 0)
    run('INSERT INTO %s(username, display_name, qt_role, library_editor, updated_at) VALUES (?,?,?,?,?) '
        'ON CONFLICT(username) DO UPDATE SET display_name=excluded.display_name, '
        'qt_role=excluded.qt_role, library_editor=excluded.library_editor, updated_at=excluded.updated_at' % t('qt_members'),
        (username, display_name or '', qt_role, int(library_editor or 0), now()))


# ---------------- 用例库操作留痕 ----------------
_AUDIT_LOCK = threading.Lock()


def _audit_json(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return value or ''


def _audit_payload(prev_hash, item_type, item_id, action, before_json, after_json,
                   operator, operator_name, ip, reason, created_at):
    raw = '\n'.join([
        prev_hash or '', item_type or '', str(int(item_id or 0)), action or '',
        before_json or '', after_json or '', operator or '', operator_name or '',
        ip or '', reason or '', created_at or '',
    ])
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def audit_library(item_type, item_id, action, before=None, after=None, reason=''):
    """写入一条不可篡改的用例库操作留痕，返回 record_hash。

    每条记录包含前一条的哈希，形成链；修改任何历史记录都会导致后续校验失败。
    """
    from flask import has_request_context, request
    ip = ''
    if has_request_context():
        ip = (request.headers.get('X-Forwarded-For') or request.remote_addr or '').split(',')[0].strip()
    with _AUDIT_LOCK:
        prev = one('SELECT record_hash FROM %s ORDER BY id DESC LIMIT 1' % t('qt_library_audit')) or {}
        prev_hash = (prev or {}).get('record_hash') or ''
        created_at = now()
        before_json = _audit_json(before)
        after_json = _audit_json(after)
        record_hash = _audit_payload(prev_hash, item_type, item_id, action, before_json, after_json,
                                     me(), my_name(), ip, reason, created_at)
        run('INSERT INTO %s(item_type,item_id,action,before_json,after_json,operator,operator_name,ip,reason,'
            'prev_hash,record_hash,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)' % t('qt_library_audit'),
            (item_type or '', int(item_id or 0), action or '', before_json, after_json,
             me(), my_name(), ip, reason or '', prev_hash, record_hash, created_at))
        return record_hash


def library_audit_logs(limit=200, item_type='', operator='', action=''):
    where, args = [], []
    if item_type:
        where.append('item_type=?')
        args.append(item_type)
    if action:
        where.append('action=?')
        args.append(action)
    if operator:
        where.append('operator=?')
        args.append(operator)
    sql = 'SELECT * FROM %s' % t('qt_library_audit')
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY id DESC LIMIT ?'
    args.append(max(1, min(int(limit or 200), 1000)))
    return q(sql, tuple(args))


def verify_library_audit():
    """校验留痕哈希链；返回 (ok, checked, first_bad_id, detail)。"""
    rows = q('SELECT * FROM %s ORDER BY id' % t('qt_library_audit'))
    prev = ''
    for r in rows:
        expect = _audit_payload(prev, r.get('item_type'), r.get('item_id'), r.get('action'),
                                r.get('before_json'), r.get('after_json'), r.get('operator'),
                                r.get('operator_name'), r.get('ip'), r.get('reason'), r.get('created_at'))
        if (r.get('prev_hash') or '') != prev or (r.get('record_hash') or '') != expect:
            return False, len(rows), r.get('id'), '第 %s 条记录哈希不匹配，留痕链可能被改动' % r.get('id')
        prev = r.get('record_hash') or ''
    return True, len(rows), 0, '全部 %d 条留痕校验通过' % len(rows)


# ---------------- 缺陷删除墓碑 ----------------
def defect_no(d):
    did = d if isinstance(d, int) else (d.get('id') if d else 0)
    return 'BUG-%04d' % int(did or 0)


def defect_is_muted(cid, description, exec_id=0):
    if cid and description and one('SELECT 1 FROM %s WHERE campaign_id=? AND description=?'
                                   % t('qt_defect_mute_rules'), (cid, description)):
        return True
    if exec_id and one('SELECT 1 FROM %s WHERE exec_id=?' % t('qt_defect_mutes'), (exec_id,)):
        return True
    return False


def mute_defect(cid, description, round_id=0, exec_id=0):
    if cid and description:
        run('INSERT OR IGNORE INTO %s(campaign_id, description, round_id, created_by, created_at) '
            'VALUES (?,?,?,?,?)' % t('qt_defect_mute_rules'), (cid, description, round_id or 0, my_name(), now()))
    if exec_id:
        run('INSERT OR REPLACE INTO %s(exec_id, created_by, created_at) VALUES (?,?,?)'
            % t('qt_defect_mutes'), (exec_id, me(), now()))


def clear_defect_mute(cid, description='', exec_id=0):
    if cid and description:
        run('DELETE FROM %s WHERE campaign_id=? AND description=?' % t('qt_defect_mute_rules'),
            (cid, description))
    if exec_id:
        run('DELETE FROM %s WHERE exec_id=?' % t('qt_defect_mutes'), (exec_id,))


def clear_mutes_for_exec(exec_id):
    e = one('SELECT * FROM %s WHERE id=?' % t('qt_executions'), (exec_id,))
    rows = q('SELECT * FROM %s WHERE exec_id=?' % t('qt_defects'), (exec_id,))
    for d in rows:
        key = d.get('bug_no') or d.get('description')
        if d.get('campaign_id') and key:
            run('DELETE FROM %s WHERE campaign_id=? AND description=?' % t('qt_defect_mute_rules'),
                (d['campaign_id'], key))
    run('DELETE FROM %s WHERE exec_id=?' % t('qt_defect_mutes'), (exec_id,))
    return e


# ---------------- 读多写少页面短缓存 ----------------
# 部门测试首页/任务列表会为每个任务聚合进度。5 秒缓存只服务于连续刷新和并发访问，
# 任何 POST 都会立即清空，避免写操作后仍看到旧数字。
_SHORT_CACHE = {}
_SHORT_LOCK = threading.RLock()


def cached_short(key, builder, ttl=5.0):
    now = time.monotonic()
    with _SHORT_LOCK:
        hit = _SHORT_CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
        value = builder()
        _SHORT_CACHE[key] = (now + ttl, value)
        return value


def clear_short_cache():
    with _SHORT_LOCK:
        _SHORT_CACHE.clear()

# ---------------- 转测任务 / 迭代 ----------------
def campaign_stats(cid):
    """任务级“计数”，只给测试报告页表头用（需求/用例/迭代/未关闭缺陷个数）。

    v17.11.4.1：这里刻意不返回执行率/通过率——那组数必须走 campaign_progress（跨迭代
    并集、按最近一次执行）。两个函数以前都能拿到“用例数”，曾出现报告页和执行页
    两套数并存，接手的人容易选错入口。要百分比请调 campaign_progress。
    """
    # 与任务页/总览/报告统一：任务自建 + 迭代引用的共享资产，跨任务按 id 去重
    reqs = len(task_requirement_ids(cid))
    cases = len(task_case_ids(cid))
    rounds = scalar('SELECT COUNT(*) FROM %s WHERE campaign_id=?' % t('qt_rounds'), (cid,))
    defects = scalar('SELECT COUNT(*) FROM %s WHERE campaign_id=? AND %s'
                     % (t('qt_defects'), defect_open_where('status')), (cid,))
    done = scalar('SELECT COUNT(*) FROM %s WHERE campaign_id=? AND status IN ("已完成","已归档")' % t('qt_rounds'), (cid,))
    return {'reqs': reqs, 'cases': cases, 'rounds': rounds, 'done_rounds': done, 'open_defects': defects}


def campaign_progress(cid):
    """任务级进度：按各迭代范围并集去重，沿用「最近一次执行」口径。

    旧版任务列表的 13 列依赖这组数：需求项/测试点/用例库/执行/执行率/通过率。
    迭代已完成时 effective_case_ids 会读冻结快照，新增用例不会改变历史结论。
    """
    rounds = q('SELECT id, status, is_release FROM %s WHERE campaign_id=? ORDER BY iteration_no, id'
               % t('qt_rounds'), (cid,))
    scope_reqs, scope_cases = set(), set()
    for r in rounds:
        sc = scope_requirement_ids(r['id'])
        scope_reqs |= sc
        # 任务累计必须包含本轮全部范围（含 BASE 基础回归用例）；传 sc 会漏掉基础用例，
        # 出现“任务累计 10 条 < 当前迭代 14 条”的倒挂。
        scope_cases |= effective_case_ids(r['id'])
    points = 0
    if scope_reqs:
        marks = ','.join('?' * len(scope_reqs))
        points = scalar('SELECT COUNT(*) FROM %s WHERE deleted_at IS NULL AND requirement_id IN (%s)'
                        % (t('qt_points'), marks), tuple(scope_reqs))
    execution_total = 0
    if rounds:
        marks = ','.join('?' * len(rounds))
        execution_total = scalar('SELECT COUNT(*) FROM %s WHERE round_id IN (%s)'
                                 % (t('qt_executions'), marks), tuple(r['id'] for r in rounds))
    executed = passed = failed = blocked = 0
    if scope_cases and rounds:
        cmarks = ','.join('?' * len(scope_cases))
        rmarks = ','.join('?' * len(rounds))
        rows = q('SELECT e.result FROM %s e JOIN (SELECT case_id, MAX(id) mid FROM %s '
                 'WHERE round_id IN (%s) AND case_id IN (%s) GROUP BY case_id) x ON x.mid=e.id'
                 % (t('qt_executions'), t('qt_executions'), rmarks, cmarks),
                 tuple(r['id'] for r in rounds) + tuple(scope_cases))
        for x in rows:
            if x['result'] in ('pass', 'fail', 'blocked'):
                executed += 1
                if x['result'] == 'pass':
                    passed += 1
                elif x['result'] == 'fail':
                    failed += 1
                else:
                    blocked += 1
    done = sum(1 for r in rounds if r['status'] in ('已完成', '已归档'))
    release_round = next((r for r in rounds if r['is_release']), None)
    blockers = []
    if not rounds:
        blockers.append('还没有迭代版本')
    elif done != len(rounds):
        blockers.append('还有 %d 个迭代未完成' % (len(rounds) - done))
    if not release_round:
        blockers.append('还没有标记发布版本')
    else:
        report_count = scalar('SELECT COUNT(*) FROM %s WHERE round_id=?' % t('qt_reports'),
                              (release_round['id'],))
        artifact_count = scalar('SELECT COUNT(*) FROM %s WHERE campaign_id=? AND round_id=? '
                                'AND category IN ("测试报告","发布版本包","测试原始数据")'
                                % t('qt_artifacts'), (cid, release_round['id']))
        if not report_count and not artifact_count:
            blockers.append('发布版本还没有测试报告或发布产物')
    return {
        'iterations_total': len(rounds), 'iterations_done': done,
        'requirement_count': len(scope_reqs), 'test_point_count': points,
        'case_total': len(scope_cases), 'execution_total': execution_total,
        'scope_case_count': len(scope_cases), 'executed_case_count': executed,
        'pass_count': passed, 'fail_count': failed, 'blocked_count': blocked,
        'exec_rate': round(executed * 100.0 / len(scope_cases), 1) if scope_cases else 0,
        'pass_rate': round(passed * 100.0 / executed, 1) if executed else 0,
        'can_archive': not blockers,
        'archive_blockers': blockers,
    }


def round_fix_defects(rid):
    """本迭代声明要修复/回归的缺陷。缺陷本身仍保留原发现轮次，不覆盖 round_id。"""
    return q('SELECT d.* FROM %s d JOIN %s x ON x.defect_id=d.id '
             'WHERE x.round_id=? ORDER BY d.id' % (t('qt_defects'), t('qt_round_fix_defects')), (int(rid),))


def set_round_fix_defects(rid, defect_ids):
    """覆盖本迭代的缺陷清单；只接受当前任务内真实存在的缺陷。"""
    rid = int(rid or 0)
    if not rid:
        return 0
    run('DELETE FROM %s WHERE round_id=?' % t('qt_round_fix_defects'), (rid,))
    ids = []
    for raw in defect_ids or []:
        try:
            did = int(raw)
        except (TypeError, ValueError):
            continue
        if did and did not in ids:
            ids.append(did)
    if not ids:
        return 0
    campaign_id = scalar('SELECT campaign_id FROM %s WHERE id=?' % t('qt_rounds'), (rid,))
    marks = ','.join('?' * len(ids))
    valid = [x['id'] for x in q('SELECT id FROM %s WHERE campaign_id=? AND id IN (%s)'
                                % (t('qt_defects'), marks), (campaign_id,) + tuple(ids))]
    for did in valid:
        run('INSERT OR IGNORE INTO %s(round_id, defect_id, created_at) VALUES (?,?,?)'
            % t('qt_round_fix_defects'), (rid, did, now()))
    return len(valid)


def round_stats(rid):
    return dict(memo(('round_stats', int(rid or 0)), lambda: _round_stats_raw(rid)))


def _round_stats_raw(rid):
    scope = scope_requirement_ids(rid)
    # 轮次范围 = 需求关联用例 + 手动带入的基础回归用例；基础用例也占执行条目。
    case_ids = effective_case_ids(rid)
    case_total = len(case_ids)
    # 只统计当前范围内的用例：移出范围/已删除用例的历史执行不能抬高完成度
    if case_ids:
        marks = ','.join('?' * len(case_ids))
        rows = q('SELECT result, COUNT(*) c FROM %s WHERE round_id=? AND case_id IN (%s) GROUP BY result'
                 % (t('qt_executions'), marks), (rid,) + tuple(case_ids))
    else:
        rows = []
    m = {r['result']: r['c'] for r in rows}
    executed = sum(m.get(k, 0) for k in ('pass', 'fail', 'blocked'))
    d = {
        'case_total': case_total,
        'pass': m.get('pass', 0), 'fail': m.get('fail', 0), 'blocked': m.get('blocked', 0),
        'notrun': max(case_total - executed, 0), 'executed': executed,
        'reqs': len(scope),
        'defects': scalar('SELECT COUNT(*) FROM %s WHERE round_id=? AND %s'
                          % (t('qt_defects'), defect_open_where('status')), (rid,)),
    }
    d['rate'] = round(d['pass'] * 100.0 / executed, 1) if executed else 0
    d['progress'] = round(executed * 100.0 / case_total, 1) if case_total else 0
    d['points'] = 0
    if scope:
        marks = ','.join('?' * len(scope))
        d['points'] = scalar('SELECT COUNT(*) FROM %s WHERE deleted_at IS NULL AND requirement_id IN (%s)'
                             % (t('qt_points'), marks), tuple(scope))
    return d


def round_notrun_cases(rid):
    """当前轮次范围内还没有有效执行结果的用例，用于报告页定位“还差哪条”。"""
    ids = effective_case_ids(rid)
    if not ids:
        return []
    marks = ','.join('?' * len(ids))
    return q('SELECT c.id, c.code, c.title FROM %s c WHERE c.deleted_at IS NULL AND c.id IN (%s) '
             'AND NOT EXISTS (SELECT 1 FROM %s e WHERE e.round_id=? AND e.case_id=c.id '
             'AND COALESCE(e.result,"") IN ("pass","fail","blocked")) ORDER BY c.id'
             % (t('qt_cases'), marks, t('qt_executions')), (rid,) + tuple(ids))


def campaign_round_rows(cid=None, status=''):
    sql = ('SELECT r.*, c.name AS campaign_name, c.product_code, c.target_version, c.owner, c.created_by AS camp_created_by '
           'FROM %s r JOIN %s c ON c.id=r.campaign_id WHERE 1=1' % (t('qt_rounds'), t('qt_campaigns')))
    args = []
    if cid:
        sql += ' AND r.campaign_id=?'
        args.append(cid)
    if status:
        sql += ' AND r.status=?'
        args.append(status)
    sql += ' ORDER BY r.campaign_id DESC, r.iteration_no DESC, r.id DESC'
    return q(sql, args)


# ---------------- 范围推导（转测单三项 + 手动增补） ----------------
def transfer_of(rid):
    # v17.11.6.0：转测单页原来一个请求要读 29 次，缓存一次即可。
    def _load():
        return one('SELECT * FROM %s WHERE round_id=?' % t('qt_transfers'), (rid,)) or {}
    return dict(memo(('transfer_of', int(rid or 0)), _load))


# ---------------- 转测包（被测文件） ----------------
BUNDLE_STATUS = ['有效', '已被替代']


def bundle_by_id(bid):
    if not bid:
        return None
    return one('SELECT * FROM %s WHERE id=?' % t('qt_transfer_bundles'), (bid,))


def active_bundle(rid):
    """本轮当前有效的转测包；无有效包时返回最近一条，便于展示历史失效包。"""
    row = one('SELECT * FROM %s WHERE round_id=? AND status="有效" ORDER BY id DESC LIMIT 1'
              % t('qt_transfer_bundles'), (rid,))
    if row:
        return row
    return one('SELECT * FROM %s WHERE round_id=? ORDER BY id DESC LIMIT 1'
               % t('qt_transfer_bundles'), (rid,))


def bundle_files(bid):
    if not bid:
        return []
    return q('SELECT * FROM %s WHERE bundle_id=? ORDER BY is_primary DESC, id'
             % t('qt_artifacts'), (bid,))


def next_bundle_no(cid):
    """系统生成可读编号：QT-产品代号-日期-序号。编号只生成一次，之后不再改。"""
    camp = one('SELECT * FROM %s WHERE id=?' % t('qt_campaigns'), (cid,)) or {}
    prefix = re.sub(r'[^A-Za-z0-9]', '', (camp.get('product_code') or '')).upper()[:10]
    if not prefix:
        prefix = 'T%s' % cid
    base = 'QT-%s-%s-' % (prefix, datetime.now().strftime('%Y%m%d'))
    seq = scalar('SELECT COUNT(*) FROM %s WHERE bundle_no LIKE ?' % t('qt_transfer_bundles'),
                 (base + '%',)) + 1
    while one('SELECT 1 FROM %s WHERE bundle_no=?' % t('qt_transfer_bundles'), (base + '%03d' % seq,)):
        seq += 1
    return base + '%03d' % seq


def regression_links(r):
    o = transfer_of(r['id'])
    raw = [str(x).strip() for x in jloads(o.get('regression_defect_nos'), []) if str(x).strip()]
    if not raw:
        return set(), set()
    ids, descs = [], []
    for x in raw:
        m = re.match(r'^BUG-(\d+)$', x, re.I)
        if m:
            ids.append(int(m.group(1)))
        else:
            descs.append(x)
    rows = []
    if ids:
        rows += q('SELECT requirement_id, case_id FROM %s WHERE id IN (%s)'
                  % (t('qt_defects'), ','.join('?' * len(ids))), tuple(ids))
    if descs:
        rows += q('SELECT requirement_id, case_id FROM %s WHERE description IN (%s)'
                  % (t('qt_defects'), ','.join('?' * len(descs))), tuple(descs))
    req_ids = {x['requirement_id'] for x in rows if x['requirement_id']}
    case_ids = {x['case_id'] for x in rows if x['case_id']}
    for c in q('SELECT id, requirement_id, point_id FROM %s WHERE id IN (%s)' % (t('qt_cases'), ','.join('?' * len(case_ids))), tuple(case_ids)) if case_ids else []:
        rid = c['requirement_id'] or (one('SELECT requirement_id FROM %s WHERE id=?' % t('qt_points'), (c['point_id'],)) or {}).get('requirement_id')
        if rid:
            req_ids.add(rid)
    return req_ids, case_ids


def scope_source_map(rid):
    """需求进入范围的原因：new_feature > baseline > defect > manual。

    v17.11.6.0：转测单页里有效用例集、完成度、缺陷统计都要它，一个请求重复算了 11 次，
    这里按轮次缓存（有写操作立即失效）。
    """
    return dict(memo(('scope_src', int(rid or 0)), lambda: _scope_source_map_raw(rid)))


def _scope_source_map_raw(rid):
    o = transfer_of(rid)
    m = {}
    for i in jloads(o.get('new_feature_req_ids'), []):
        m[int(i)] = 'new_feature'
    for i in jloads(o.get('basic_feature_req_ids'), []):
        m.setdefault(int(i), 'baseline')
    defect_reqs, _ = regression_links({'id': rid})
    for i in defect_reqs:
        m.setdefault(int(i), 'defect')
    for row in q('SELECT requirement_id FROM %s WHERE round_id=?' % t('qt_iter_reqs'), (rid,)):
        m.setdefault(int(row['requirement_id']), 'manual')
    r = one('SELECT campaign_id FROM %s WHERE id=?' % t('qt_rounds'), (rid,)) or {}
    alive = {x['id'] for x in q('SELECT id FROM %s WHERE deleted_at IS NULL AND (campaign_id=? OR campaign_id=0)'
                                % t('qt_requirements'), (r.get('campaign_id') or 0,))}
    return {k: v for k, v in m.items() if k in alive}


def scope_requirement_ids(rid):
    return set(scope_source_map(rid).keys())


def excluded_case_ids(rid):
    return {x['case_id'] for x in q('SELECT case_id FROM %s WHERE round_id=?' % t('qt_iter_exclusions'), (rid,))}


def _drop_defect_cases(ids):
    """v17.9.54.3：历史上由缺陷自动生成的「验证缺陷」用例不再计入本轮用例集。"""
    ids = set(ids or ())
    if not ids:
        return ids
    marks = ','.join('?' * len(ids))
    rows = q('SELECT id FROM %s WHERE id IN (%s) AND COALESCE(origin,"")="defect"'
             % (t('qt_cases'), marks), tuple(ids))
    return ids - {int(r['id']) for r in rows}


def effective_case_ids(rid, scope_ids=None):
    """测试范围内需求关联的全部用例（含测试点挂载）+ 回归缺陷直接关联用例 − 手动移出 + 手动增补。

    已完成/已归档迭代优先使用完成时冻结的 case_snapshot，后续新增用例不会改变历史结论。
    v17.11.6.0：同一请求内按（轮次, 范围）缓存，避免一页里重复算 5 次。
    """
    key = ('eff_cases', int(rid or 0), None if scope_ids is None else tuple(sorted(int(x) for x in scope_ids)))
    return set(memo(key, lambda: _effective_case_ids_raw(rid, scope_ids)))


def _effective_case_ids_raw(rid, scope_ids=None):
    r = one('SELECT status, case_snapshot FROM %s WHERE id=?' % t('qt_rounds'), (rid,)) or {}
    if r.get('status') in ('已完成', '已归档') and r.get('case_snapshot'):
        snap = {int(x) for x in jloads(r['case_snapshot'], []) if str(x).isdigit()}
        if not snap:
            return set()
        marks = ','.join('?' * len(snap))
        return _drop_defect_cases({x['id'] for x in q('SELECT id FROM %s WHERE deleted_at IS NULL AND id IN (%s)'
                                                      % (t('qt_cases'), marks), tuple(snap))})
    explicit_scope = scope_ids is not None
    if scope_ids is None:
        scope_ids = scope_requirement_ids(rid)
    ids = set()
    if scope_ids:
        marks = ','.join('?' * len(scope_ids))
        ids |= {x['id'] for x in q('SELECT id FROM %s WHERE deleted_at IS NULL AND (requirement_id IN (%s) OR point_id IN (SELECT id FROM %s WHERE requirement_id IN (%s)))'
                                   % (t('qt_cases'), marks, t('qt_points'), marks), tuple(scope_ids) + tuple(scope_ids))}
    _, defect_cases = regression_links({'id': rid})
    ids |= defect_cases
    if explicit_scope:
        # 按单条需求取用例时，只取挂在该需求（或其测试点）下的轮次用例；
        # 不能把本轮所有增补用例都算进来，否则每个需求组会重复展示全部用例。
        marks = ','.join('?' * len(scope_ids))
        iter_rows = q('SELECT DISTINCT c.id FROM %s i JOIN %s c ON c.id=i.case_id '
                      'WHERE i.round_id=? AND c.deleted_at IS NULL AND c.requirement_id IN (%s)'
                      % (t('qt_iter_cases'), t('qt_cases'), marks),
                      (rid,) + tuple(scope_ids))
        ids |= {x['id'] for x in iter_rows}
    else:
        ids |= {x['case_id'] for x in q('SELECT case_id FROM %s WHERE round_id=?' % t('qt_iter_cases'), (rid,))}
    ids -= excluded_case_ids(rid)
    return _drop_defect_cases(ids)


# ---------------- 平台契约同步 ----------------
def _demand_db():
    # 需求库是另一个插件库：这里必须用独立连接，不能复用当前请求里
    # dept_testing 的共享连接，否则跨库写会出现“看起来更新了、请求结束又回滚”。
    try:
        path = _plugin_db_path('demand_order')
        if not path:
            return None
        import sqlite3
        con = sqlite3.connect(path, timeout=30.0)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA busy_timeout = 30000')
        return con
    except Exception:
        return None


def demand_options(product='', version=''):
    """平台需求工单候选（同产品/同版本优先），供手工关联。"""
    con = _demand_db()
    if con is None:
        return []
    try:
        rows = con.execute('SELECT id, no, title, status, version_no, version_product FROM demand_order_orders ORDER BY id DESC').fetchall()
    except Exception:
        return []
    out = []
    for r in rows:
        d = dict(r)
        d['match'] = (d.get('version_no') or '') == (version or '') and (d.get('version_product') or '') == (product or '')
        out.append(d)
    out.sort(key=lambda x: (not x['match'], -x['id']))
    return out


def link_demand(campaign_id):
    """自动关联：需求标题 + 版本 + 产品与平台工单一致时写入 demand_no/demand_id。"""
    camp = one('SELECT * FROM %s WHERE id=?' % t('qt_campaigns'), (campaign_id,))
    if not camp:
        return 0
    con = _demand_db()
    if con is None:
        return 0
    try:
        rows = con.execute('SELECT id, no, title, version_no, version_product FROM demand_order_orders').fetchall()
    except Exception:
        return 0
    index = {}
    loose = {}
    for r in rows:
        title = (r['title'] or '').strip()
        ver = normalize_version(r['version_no'])
        prod = (r['version_product'] or '').strip()
        index.setdefault((title, ver, prod), (r['id'], r['no'], prod))
        loose.setdefault((title, ver), (r['id'], r['no'], prod))
    n = 0
    product = (camp.get('product_code') or '').strip()
    for req in q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NULL' % t('qt_requirements'), (campaign_id,)):
        if req.get('demand_no'):
            continue
        title = (req['title'] or '').strip()
        ver = normalize_version(camp.get('target_version'))
        hit = index.get((title, ver, product))
        if not hit and not product:
            hit = loose.get((title, ver))
        if not hit:
            continue
        run('UPDATE %s SET demand_id=?, demand_no=?, updated_at=? WHERE id=?' % t('qt_requirements'),
            (hit[0], hit[1], now(), req['id']))
        n += 1
        if not product and hit[2]:
            product = hit[2]
            run('UPDATE %s SET product_code=?, updated_at=? WHERE id=?' % t('qt_campaigns'), (product, now(), campaign_id))
    try:
        backfill_requirement_plans(campaign_id)
    except Exception:
        pass
    return n


def backfill_requirement_plans(campaign_id=None):
    """把需求工单当前测试方案补到测试需求快照（只补空字段，不覆盖转测时的原值）。

    老版本只复制了需求标题/实现方案，没有带测试范围、测试要点和开发自测点，
    接测后的测试范围页就会“只看到一个需求行”。这里按 demand_id 回读当前方案，
    让存量任务也能看到需求工单里已经定过的内容；新转测由 version_chain 直接落快照。
    """
    con = _demand_db()
    if con is None:
        return 0
    sql = ('SELECT id, demand_id FROM %s WHERE deleted_at IS NULL '
           'AND COALESCE(demand_id,0)>0 AND ('
           'COALESCE(test_scope,"")="" OR COALESCE(qa_test_points,"")="" '
           'OR COALESCE(self_test_points,"")="" OR COALESCE(dev_plan,"")="" '
           'OR COALESCE(change_scope,"")="")' % t('qt_requirements'))
    args = ()
    if campaign_id:
        sql += ' AND campaign_id=?'
        args = (int(campaign_id),)
    rows = q(sql + ' ORDER BY id', args)
    n = 0
    for req in rows:
        try:
            scheme = con.execute(
                'SELECT dev_plan, change_scope, test_scope, qa_test_points, self_test_points '
                'FROM demand_order_schemes WHERE order_id=? '
                'ORDER BY COALESCE(is_current,0) DESC, id DESC LIMIT 1', (int(req['demand_id']),)).fetchone()
        except Exception:
            scheme = None
        if not scheme:
            continue
        scheme = dict(scheme)
        run('UPDATE %s SET dev_plan=CASE WHEN COALESCE(dev_plan,"")="" THEN ? ELSE dev_plan END, '
            'change_scope=CASE WHEN COALESCE(change_scope,"")="" THEN ? ELSE change_scope END, '
            'test_scope=CASE WHEN COALESCE(test_scope,"")="" THEN ? ELSE test_scope END, '
            'qa_test_points=CASE WHEN COALESCE(qa_test_points,"")="" THEN ? ELSE qa_test_points END, '
            'self_test_points=CASE WHEN COALESCE(self_test_points,"")="" THEN ? ELSE self_test_points END, '
            'test_plan_snapshot_at=CASE WHEN COALESCE(test_plan_snapshot_at,"")="" THEN ? ELSE test_plan_snapshot_at END, '
            'updated_at=? WHERE id=?'
            % t('qt_requirements'),
            (scheme.get('dev_plan') or '', scheme.get('change_scope') or '', scheme.get('test_scope') or '',
             scheme.get('qa_test_points') or '', scheme.get('self_test_points') or '', now(), now(), int(req['id'])))
        n += 1
    try:
        con.close()
    except Exception:
        pass
    return n


def _item_result(rid, req_id, case_ids):
    if not case_ids:
        return 'notrun', (0, 0, 0, 0)
    marks = ','.join('?' * len(case_ids))
    rows = q('SELECT result, COUNT(*) c FROM %s WHERE round_id=? AND case_id IN (%s) GROUP BY result'
             % (t('qt_executions'), marks), (rid,) + tuple(case_ids))
    m = {r['result']: r['c'] for r in rows}
    total, p, f, b = len(case_ids), m.get('pass', 0), m.get('fail', 0), m.get('blocked', 0)
    if f:
        res = 'fail'
    elif b:
        res = 'blocked'
    elif p >= total:
        res = 'pass'
    else:
        res = 'notrun'
    return res, (total, p, f, b)


def sync_round(rid, write_back=False):
    """把迭代的用例执行结果投影到 dt_batches/dt_items（平台只读契约）。"""
    ensure()
    r = one('SELECT * FROM %s WHERE id=?' % t('qt_rounds'), (rid,))
    if not r:
        return None
    camp = one('SELECT * FROM %s WHERE id=?' % t('qt_campaigns'), (r['campaign_id'],)) or {}
    version = normalize_version(r['version_no'] or camp.get('target_version') or '')
    product = camp.get('product_code') or ''
    con = db()
    batch = None
    if r.get('batch_id'):
        batch = one('SELECT * FROM %s WHERE id=?' % t('dt_batches'), (r['batch_id'],))
    if not batch:
        batch = one('SELECT * FROM %s WHERE round_id=? AND COALESCE(source,"")="qt"' % t('dt_batches'), (rid,))
    if not batch:
        batch_no = 'QT-%s-%04d' % (datetime.now().strftime('%Y%m%d'), rid)
        bid = run('INSERT INTO %s(batch_no, name, version_no, product_code, status, total, passed, failed, blocked, '
                  'conclusion, scope_json, created_by, created_at, updated_at, round_id, campaign_id, source) '
                  'VALUES (?,?,?,?,?,0,0,0,0,"",?,?,?,?,?,?,"qt")' % t('dt_batches'),
                  (batch_no, '%s / %s' % (camp.get('name') or '', r['name']), version, product,
                   '测试中', json.dumps(['新增设计', '基线回归'], ensure_ascii=False), r.get('created_by') or '',
                   now(), now(), rid, r['campaign_id']))
        run('UPDATE %s SET batch_id=? WHERE id=?' % t('qt_rounds'), (bid, rid))
        batch = one('SELECT * FROM %s WHERE id=?' % t('dt_batches'), (bid,))
    # 同步批次主信息（验收退回产生的「已作废」批次不得被自动同步复活）
    voided = bool(batch) and batch.get('status') == '已作废'
    if voided:
        status = '已作废'
    elif r['status'] in ('已完成', '已归档'):
        status = '测试完成'
    elif r['status'] == '测试中' or round_stats(rid)['executed']:
        # 已接测但尚未执行也要显示“测试中”，不能停在“待测试”与双确认状态矛盾。
        status = '测试中'
    else:
        status = '待测试'
    con.execute('UPDATE %s SET name=?, version_no=?, product_code=?, status=?, round_id=?, campaign_id=?, updated_at=? WHERE id=?'
                % t('dt_batches'),
                ('%s / %s' % (camp.get('name') or '', r['name']), version, product, status, rid,
                 r['campaign_id'], now(), batch['id']))
    con.commit()
    # 需求 → 明细
    scope = scope_source_map(rid)
    existing = {x['requirement_id']: x for x in q('SELECT * FROM %s WHERE batch_id=?' % t('dt_items'), (batch['id'],)) if x.get('requirement_id')}
    seen = set()
    for req_id, source in scope.items():
        req = one('SELECT * FROM %s WHERE id=?' % t('qt_requirements'), (req_id,))
        if not req:
            continue
        seen.add(req_id)
        case_ids = {c['id'] for c in q('SELECT id FROM %s WHERE deleted_at IS NULL AND (requirement_id=? OR point_id IN (SELECT id FROM %s WHERE requirement_id=?))'
                                       % (t('qt_cases'), t('qt_points')), (req_id, req_id))}
        case_ids = case_ids & effective_case_ids(rid, {req_id})
        res, (total, p, f, b) = _item_result(rid, req_id, case_ids)
        pts = [x['title'] for x in q('SELECT title FROM %s WHERE requirement_id=? AND deleted_at IS NULL ORDER BY id LIMIT 8' % t('qt_points'), (req_id,))]
        values = (req.get('demand_id') or 0, req.get('demand_no') or '', req['title'], version, req.get('acceptance') or '',
                  '、'.join(pts), RESULT_TO_DT[res], ('来源：%s' % source), total, p, f, b)
        old = existing.get(req_id)
        if old:
            con.execute('UPDATE %s SET order_id=?, order_no=?, title=?, version_no=?, acceptance=?, test_points=?, '
                        'result=?, note=?, case_total=?, case_pass=?, case_fail=?, case_blocked=? WHERE id=?'
                        % t('dt_items'), values + (old['id'],))
        else:
            con.execute('INSERT INTO %s(batch_id, order_id, order_no, title, version_no, acceptance, test_points, result, note, '
                        'case_total, case_pass, case_fail, case_blocked, requirement_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)'
                        % t('dt_items'), (batch['id'],) + values + (req_id,))
    # 范围外明细清理（执行历史留在 qt_executions，批次投影不应继续计数）
    for req_id, item in existing.items():
        if req_id not in seen:
            con.execute('DELETE FROM %s WHERE id=?' % t('dt_items'), (item['id'],))
    con.commit()
    _recount_batch(batch['id'])
    if write_back:
        _write_back_demands(batch['id'])
    return batch['id']


def _recount_batch(bid):
    items = q('SELECT * FROM %s WHERE batch_id=?' % t('dt_items'), (bid,))
    total = len(items)
    p = sum(1 for x in items if x['result'] == '通过')
    f = sum(1 for x in items if x['result'] == '不通过')
    b = sum(1 for x in items if x['result'] == '阻塞')
    batch = one('SELECT * FROM %s WHERE id=?' % t('dt_batches'), (bid,))
    conclusion = batch.get('conclusion') or ''
    executed = sum(1 for x in items if x['result'] != '待测试')
    if batch.get('status') == '已作废':
        pass
    elif not conclusion or batch.get('status') != '测试完成':
        if not total or not executed:
            conclusion = '待测试'
        else:
            conclusion = '通过' if p == total else ('不通过' if f else ('部分阻塞' if b else '测试中'))
    con = db()
    con.execute('UPDATE %s SET total=?, passed=?, failed=?, blocked=?, conclusion=?, updated_at=? WHERE id=?'
                % t('dt_batches'), (total, p, f, b, conclusion, now(), bid))
    con.commit()
    return total, p, f, b


def demand_owner(order_id):
    """从需求工单带出开发责任人；测试需求里的 developer 为空时用于缺陷指派。"""
    con = _demand_db()
    if con is None or not order_id:
        return ''
    try:
        row = con.execute('SELECT dev_owner, scheme_owner, owner FROM demand_order_orders WHERE id=?',
                          (int(order_id),)).fetchone()
        if not row:
            return ''
        return (row['dev_owner'] or row['scheme_owner'] or row['owner'] or '').strip()
    except Exception:
        return ''
    finally:
        con.close()


def _set_demand_status(order_id, status, note):
    con = _demand_db()
    if con is None or not order_id:
        return False
    rank = {'待评审': 0, '待方案': 1, '待测试方案': 2, '方案已定': 3, '交付中': 4,
            '待验收确认': 5, '验收通过': 6, '已发布': 7, '已关闭': 9}
    try:
        row = con.execute('SELECT status FROM demand_order_orders WHERE id=?', (order_id,)).fetchone()
        allow_reopen = bool(row) and status == '交付中' and row['status'] == '待验收确认'
        if row and not allow_reopen and rank.get(status, 0) <= rank.get(row['status'], 0):
            return False
        con.execute('UPDATE demand_order_orders SET status=?, updated_at=? WHERE id=?', (status, now(), order_id))
        con.execute('INSERT INTO demand_order_timeline (order_id, action, detail, operator, created_at) VALUES (?,?,?,?,?)',
                    (order_id, '部门测试结论', note, my_name() or me(), now()))
        con.commit()
        return True
    except Exception:
        return False


def _note_demand(order_id, action, note):
    """只写需求履历、不改需求状态（v17.11.7.0：测试结论只做只读证据）。"""
    con = _demand_db()
    if con is None or not order_id:
        return False
    try:
        con.execute('INSERT INTO demand_order_timeline (order_id, action, detail, operator, created_at) '
                    'VALUES (?,?,?,?,?)', (int(order_id), action, note, my_name() or me(), now()))
        con.commit()
        return True
    except Exception:
        return False


def _write_back_demands(bid):
    """把本轮结论写成需求履历里的只读证据，不改需求状态（v17.11.7.0）。

    验收环节取消后，需求状态只由「关闭」这一个动作改变：
    版本发布评审时勾选关闭，或需求工单里手动关闭。测试结论、用例结果只做证据留痕，
    未关闭的需求可以被后续任何版本/独立测试再次纳入。
    """
    batch = one('SELECT batch_no, conclusion, round_id FROM %s WHERE id=?' % t('dt_batches'), (bid,)) or {}
    label = batch.get('batch_no') or ('#%s' % bid)
    round_row = one('SELECT conclusion FROM %s WHERE id=?' % t('qt_rounds'),
                    (batch.get('round_id') or 0,)) or {}
    conclusion = (round_row.get('conclusion') or batch.get('conclusion') or '').strip()
    for item in q('SELECT * FROM %s WHERE batch_id=?' % t('dt_items'), (bid,)):
        if not item.get('order_id'):
            continue
        if item['result'] == '待测试':
            continue
        _note_demand(item['order_id'], '部门测试结论',
                     '测试批次 %s：本需求用例 %s 条通过 / %s 失败 / %s 阻塞'
                     '（本需求判定：%s；本轮结论：%s）。需求状态不变，关闭由发布评审勾选或人工完成。'
                     % (label, item.get('case_pass') or 0, item.get('case_fail') or 0,
                        item.get('case_blocked') or 0, item.get('result') or '未执行',
                        conclusion or '未判定'))


def product_options():
    """产品下拉选项：[{code, name}]。优先用版本规划的产品表（有中文名），
    再补上用例库里出现过、产品表里没有的代码，保证老数据也能选到。"""
    out, seen = [], set()
    try:
        con = get_plugin_db('version_plan')
        for r in con.execute('SELECT code, name FROM version_plan_products ORDER BY code').fetchall():
            code = (r['code'] if not isinstance(r, dict) else r.get('code')) or ''
            name = (r['name'] if not isinstance(r, dict) else r.get('name')) or ''
            if code and code not in seen:
                seen.add(code)
                out.append({'code': code, 'name': name or code})
        con.close()
    except Exception:
        pass
    try:
        for r in q('SELECT DISTINCT product_code FROM %s WHERE COALESCE(product_code,"")<>"" '
                   'ORDER BY product_code' % t('qt_cases')):
            code = (r.get('product_code') or '').strip()
            if code and code not in seen:
                seen.add(code)
                out.append({'code': code, 'name': code})
    except Exception:
        pass
    try:
        for r in q('SELECT DISTINCT product_code FROM %s WHERE COALESCE(product_code,"")<>"" '
                   'ORDER BY product_code' % t('qt_defects')):
            code = (r.get('product_code') or '').strip()
            if code and code not in seen:
                seen.add(code)
                out.append({'code': code, 'name': code})
    except Exception:
        pass
    return out


def product_name_map():
    return {p['code']: p['name'] for p in product_options()}


def latest_round_summary(version_no, product_code=''):
    """某版本最新一轮的测试结论（发布评审/版本页只读展示用）。

    “最新轮”= 同一版本（含 -R2/-REG 迭代）里最新完成的一轮；按完成时间取，
    没有完成时间的按 id 兜底。作废批次（存量旧口径）不参与。
    """
    version_no = (version_no or '').strip()
    if not version_no:
        return {}
    try:
        con = db()
        rows = [dict(x) for x in con.execute(
            'SELECT * FROM dt_batches WHERE (version_no=? OR version_no LIKE ?) '
            'AND (?="" OR COALESCE(product_code,"")=?) '
            'AND COALESCE(status,"") NOT IN ("已作废") '
            'ORDER BY COALESCE(completed_at,"") DESC, id DESC',
            (version_no, version_no + '-%', product_code or '', product_code or '')).fetchall()]
    except Exception:
        return {}
    if not rows:
        return {}
    row = rows[0]
    rid = row.get('round_id') or 0
    rnd = one('SELECT * FROM %s WHERE id=?' % t('qt_rounds'), (rid,)) or {}
    # dt_batches.total 是「转测需求条目数」，不是用例数；用例数按明细累加，免得页面上
    # 出现「用例 0/1 通过」这种把需求条数当用例数的误导数字。
    items = q('SELECT case_total, case_pass, case_fail, case_blocked FROM %s WHERE batch_id=?'
              % t('dt_items'), (row.get('id'),))
    case_total = sum(int(x.get('case_total') or 0) for x in items)
    case_pass = sum(int(x.get('case_pass') or 0) for x in items)
    case_fail = sum(int(x.get('case_fail') or 0) for x in items)
    case_block = sum(int(x.get('case_blocked') or 0) for x in items)
    return {
        'batch_id': row.get('id'), 'batch_no': row.get('batch_no') or '',
        'round_id': rid, 'version_no': row.get('version_no') or '',
        'round_name': (rnd.get('name') or '') if rnd else '',
        'conclusion': (rnd.get('conclusion') or row.get('conclusion') or '').strip(),
        'completed_at': (rnd.get('completed_at') or row.get('completed_at') or ''),
        'completed_by': (rnd.get('completed_by') or row.get('completed_by') or ''),
        'case_total': case_total, 'case_pass': case_pass,
        'case_fail': case_fail, 'case_block': case_block,
        'demand_total': int(row.get('total') or 0),
        'waiver': (rnd.get('waiver_note') or '') if rnd else '',
        'rounds': len(rows),
    }


def write_independent_verdicts(rid):
    """独立测试完成时，按需求写一条只读「独立验证结论」到需求履历。

    独立测试没有版本发布门禁，也没有轮次结论；但需求侧必须能看到“独立测过、
    用例全过/没过”，否则改成手动关闭后，产品负责人关单时没有任何证据。
    只写履历、不改需求状态。
    """
    r = one('SELECT * FROM %s WHERE id=?' % t('qt_rounds'), (rid,)) or {}
    bid = r.get('batch_id') or 0
    if not bid:
        return 0
    batch = one('SELECT batch_no FROM %s WHERE id=?' % t('dt_batches'), (bid,)) or {}
    label = batch.get('batch_no') or ('#%s' % bid)
    camp = one('SELECT name FROM %s WHERE id=?' % t('qt_campaigns'), (r.get('campaign_id') or 0,)) or {}
    written = 0
    for item in q('SELECT * FROM %s WHERE batch_id=?' % t('dt_items'), (bid,)):
        if not item.get('order_id') or item.get('result') == '待测试':
            continue
        verdict = item.get('result') or '未执行'
        if verdict == '通过':
            hint = '全部有效用例通过，可作为关闭依据'
        elif verdict == '阻塞':
            hint = '有阻塞用例，需确认阻塞原因后再决定是否关闭'
        else:
            hint = '有用例不通过，建议修完重测或明确接受风险后再关闭'
        ok = _note_demand(item['order_id'], '独立测试结论',
                          '独立测试 %s（%s）：本需求用例 %s 条通过 / %s 失败 / %s 阻塞，判定「%s」；%s。'
                          '需求状态不变，关闭由版本发布评审勾选或人工完成。'
                          % (label, (camp or {}).get('name') or '独立验证',
                             item.get('case_pass') or 0, item.get('case_fail') or 0,
                             item.get('case_blocked') or 0, verdict, hint))
        if ok:
            written += 1
    return written


def open_defect_count(campaign_id, round_id=None):
    """本任务未关闭缺陷数（已关闭之外都算未关闭）。"""
    sql = 'SELECT COUNT(*) FROM %s WHERE campaign_id=? AND %s' % (t('qt_defects'), defect_open_where('status'))
    args = [campaign_id]
    if round_id:
        sql += ' AND (COALESCE(round_id,0)=? OR COALESCE(round_id,0)=0)'
        args.append(round_id)
    return scalar(sql, tuple(args))


def _remove_report_file(url):
    """本地报告文件清理（只处理 local: 记录，外部链接登记不动）。"""
    import os as _os
    url = (url or '')
    if not url.startswith('local:'):
        return
    base = _os.path.dirname(_plugin_db_path(PID) or '')
    path = _os.path.join(base, 'dept_testing_uploads', 'reports', _os.path.basename(url[6:]))
    try:
        if _os.path.exists(path):
            _os.remove(path)
    except OSError:
        pass


def _write_round_report(rid, conclusion):
    """测试完成后生成部门测试原始报告：发布资料包 04 证据必须有它。"""
    import html
    r = one('SELECT * FROM %s WHERE id=?' % t('qt_rounds'), (rid,)) or {}
    camp = one('SELECT * FROM %s WHERE id=?' % t('qt_campaigns'), (r.get('campaign_id'),)) or {}
    st = round_stats(rid)
    items = q('SELECT * FROM %s WHERE batch_id=?' % t('dt_items'), (r.get('batch_id'),)) if r.get('batch_id') else []
    defects = round_defects(rid)
    rows = ''.join('<tr><td>%s</td><td>%s</td><td>%s</td><td>%s/%s/%s</td><td>%s</td></tr>' % (
        html.escape(str(x.get('order_no') or '')), html.escape(str(x.get('title') or '')),
        html.escape(str(x.get('version_no') or '')), x.get('case_total') or 0, x.get('case_pass') or 0,
        x.get('case_fail') or 0, html.escape(str(x.get('result') or ''))) for x in items)
    drow = ''.join('<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>' % (
        html.escape(str(x.get('no') or '')), html.escape(str(x.get('title') or '')),
        html.escape(str(x.get('severity') or '')), html.escape(str(x.get('status') or '')),
        html.escape(str(x.get('assignee') or ''))) for x in defects)
    body = """<!doctype html><meta charset="utf-8"><title>部门测试原始报告 %(rid)s</title>
<style>body{font-family:-apple-system,"Microsoft YaHei",sans-serif;max-width:980px;margin:32px auto;color:#1f2937;line-height:1.7}
h1{font-size:22px}h2{font-size:16px;margin-top:26px}table{border-collapse:collapse;width:100%%;font-size:13px}
th,td{border:1px solid #d1d5db;padding:6px 8px;text-align:left}th{background:#f3f4f6}
.k{display:inline-block;margin-right:22px}</style>
<h1>部门测试原始报告 · %(name)s</h1>
<div><span class="k">产品/版本：%(product)s / %(version)s</span><span class="k">轮次：#%(rid)s</span>
<span class="k">结论：%(conclusion)s</span><span class="k">完成人：%(by)s</span><span class="k">完成时间：%(at)s</span></div>
<div><span class="k">用例 %(total)s 条</span><span class="k">通过 %(pass)s</span><span class="k">失败 %(fail)s</span><span class="k">阻塞 %(blocked)s</span><span class="k">通过率 %(rate)s%%</span></div>
<h2>需求范围与结果</h2><table><tr><th>需求单号</th><th>标题</th><th>版本</th><th>用例(总/过/败)</th><th>结果</th></tr>%(rows)s</table>
<h2>缺陷</h2><table><tr><th>单号</th><th>标题</th><th>严重度</th><th>状态</th><th>负责人</th></tr>%(drows)s</table>
<h2>遗留风险说明</h2><div>%(waiver)s</div>
<p style="color:#6b7280;font-size:12px;margin-top:24px">本报告由部门测试插件在完成轮次时自动生成，作为发布资料包 04_测试证据 的原始报告。</p>""" % {
        'rid': rid, 'name': html.escape(str(camp.get('name') or r.get('name') or '')), 'product': html.escape(str(camp.get('product_code') or '')),
        'version': html.escape(str(r.get('version_no') or camp.get('target_version') or '')), 'conclusion': html.escape(str(conclusion or '')),
        'by': html.escape(str(my_name() or '')), 'at': html.escape(str(now())), 'total': st['case_total'], 'pass': st['pass'],
        'fail': st['fail'], 'blocked': st['blocked'], 'rate': st['rate'], 'rows': rows, 'drows': drow,
        'waiver': html.escape(str(r.get('waiver_note') or '无'))
    }
    base = os.path.dirname(_plugin_db_path(PID) or '')
    folder = os.path.join(base, 'dept_testing_uploads', 'reports'); os.makedirs(folder, exist_ok=True)
    fname = '%s_%s_raw.html' % (rid, datetime.now().strftime('%Y%m%d%H%M%S%f'))
    with open(os.path.join(folder, fname), 'w', encoding='utf-8') as f:
        f.write(body)
    # 只维护「原始报告」自己这一行：按标题识别，绝不覆盖用户生成的「测试报告」行
    raw_title = '轮次 #%s 部门测试原始报告' % rid
    rows = q('SELECT * FROM %s WHERE round_id=? ORDER BY id DESC' % t('qt_reports'), (rid,))
    keep = None
    for rp in rows:
        url = (rp.get('url') or '')
        if (rp.get('title') or '') != raw_title and not (url.startswith('local:') and '_raw.html' in url):
            continue
        if keep is None:
            keep = rp
            continue
        _remove_report_file(url)
        run('DELETE FROM %s WHERE id=?' % t('qt_reports'), (rp['id'],))
    if keep:
        old_url = keep.get('url') or ''
        if os.path.basename(old_url[6:]) != fname:
            _remove_report_file(old_url)
        run('UPDATE %s SET title=?, url=?, uploaded_by=?, uploaded_at=? WHERE id=?' % t('qt_reports'),
            (raw_title, 'local:' + fname, my_name(), now(), keep['id']))
    else:
        run('INSERT INTO %s(round_id, title, url, uploaded_by, uploaded_at) VALUES (?,?,?,?,?)' % t('qt_reports'),
            (rid, raw_title, 'local:' + fname, my_name(), now()))
    return fname


def complete_round(rid, conclusion='', waiver='', write_back_demands=True, judge=True):
    """完成迭代：状态置完成、写回需求、刷新批次。返回 (是否成功, 失败原因)。

    v17.11.7.0：结论只有「通过 / 不通过」两档。判「通过」要求全部用例执行且通过、
    无未关闭缺陷（阻塞也算没过）；判「不通过」必须写明原因，且不回滚任何东西
    （批次保留、版本留在测试中、WBS 不动），修完在同一任务里新开一轮复测。
    write_back_demands=False：独立测试用——只写需求履历证据，不改需求状态。
    judge=False：独立测试用——不判轮次结论，只收口执行事实。
    """
    r = one('SELECT * FROM %s WHERE id=?' % t('qt_rounds'), (rid,))
    if not r:
        return False, '迭代不存在'
    if r.get('batch_id'):
        b = one('SELECT status FROM %s WHERE id=?' % t('dt_batches'), (r['batch_id'],)) or {}
        if b.get('status') == '已作废':
            return False, '该批次已被验收退回作废，不能再次完成；请新建迭代重新转测'
    stats = round_stats(rid)
    if not stats['case_total']:
        return False, '测试范围内还没有用例，不能完成迭代'
    if stats['notrun']:
        return False, '还有 %d 条用例未执行，不能完成迭代' % stats['notrun']
    uncovered = []
    for req_id in scope_requirement_ids(rid):
        if not effective_case_ids(rid, {req_id}):
            req = one('SELECT code, title FROM %s WHERE id=?' % t('qt_requirements'), (req_id,)) or {}
            uncovered.append((req.get('code') or '').strip() or (req.get('title') or '')[:20] or str(req_id))
    if uncovered:
        return False, '以下需求还没有用例：%s' % '、'.join(uncovered[:5])
    waiver = (waiver or '').strip()
    open_defects = open_defect_count(r.get('campaign_id'), rid)
    if not judge:
        # 独立测试：只收口执行事实，不判结论；结论只为“通过/不通过”两档
        conclusion = ''
        waiver = ''
    else:
        # v17.11.7.0：结论收敛为两档（通过 / 不通过）。「有条件通过」退役，
        # 带风险上线只在发布评审由产品负责人确认一次。
        if conclusion not in ('通过', '不通过'):
            conclusion = ''
        if not conclusion:
            conclusion = '不通过' if (stats['fail'] or stats['blocked'] or open_defects) else '通过'
        if conclusion == '通过' and (stats['fail'] or stats['blocked'] or open_defects):
            detail = []
            if stats['fail']:
                detail.append('%d 条用例不通过' % stats['fail'])
            if stats['blocked']:
                detail.append('%d 条用例阻塞' % stats['blocked'])
            if open_defects:
                detail.append('%d 条缺陷未关闭' % open_defects)
            return False, ('本轮还有%s，不能判「通过」。请先修复并重跑，或判「不通过」写明原因；'
                           '确实要带风险上线，由产品负责人在发布评审里确认。' % '、'.join(detail))
        if conclusion == '不通过' and len(waiver) < 10:
            return False, '判「不通过」必须写清没过原因与后续安排（谁修、怎么复核），至少 10 个字'
    snapshot = json.dumps(sorted(effective_case_ids(rid)), ensure_ascii=False)
    run('UPDATE %s SET status="已完成", conclusion=?, completed_by=?, completed_at=?, case_snapshot=?, '
        'waiver_note=?, open_defects_at_complete=?, updated_at=? WHERE id=?'
        % t('qt_rounds'), (conclusion, my_name(), now(), snapshot, waiver, open_defects, now(), rid))
    # 先落原始报告再写回需求；报告失败不能阻断测试闭环，但要留在日志里可追。
    try:
        _write_round_report(rid, conclusion)
    except Exception:
        pass
    bid = sync_round(rid, write_back=bool(write_back_demands))
    con = db()
    con.execute('UPDATE %s SET status="测试完成", conclusion=?, completed_by=?, completed_at=?, updated_at=? WHERE id=?'
                % t('dt_batches'), (conclusion, my_name(), now(), now(), bid))
    con.commit()
    _recount_batch(bid)
    # 测试完成即按事实推进版本主状态：测试中 → 待发布评审。
    try:
        campaign = one('SELECT product_code, target_version FROM %s WHERE id=?' % t('qt_campaigns'),
                       (r.get('campaign_id'),)) or {}
        product = campaign.get('product_code') or ''
        version = campaign.get('target_version') or r.get('version_no') or ''
        if product and version:
            import version_chain
            version_chain.reconcile_version_status(version, product)
    except Exception:
        pass
    return True, ''


def recompute_round_status(rid):
    r = one('SELECT * FROM %s WHERE id=?' % t('qt_rounds'), (rid,))
    if not r or r['status'] in ('已完成', '已归档'):
        return
    st = round_stats(rid)
    new = '测试中' if (st['executed'] or r['status'] == '测试中') else '准备中'
    run('UPDATE %s SET status=?, updated_at=? WHERE id=?' % t('qt_rounds'), (new, now(), rid))


# ---------------- v17.8.9.0：基础用例 / 套件 / 引用 / 双确认 ----------------
def sha(text):
    import hashlib
    return hashlib.sha1((text or '').encode('utf-8')).hexdigest()[:16]


def case_hash(row):
    """用例内容指纹：标题 + 前置 + 步骤 + 预期 + 设计方法。"""
    if not row:
        return ''
    parts = [row.get('title'), row.get('precondition'), row.get('steps'),
             row.get('expected'), row.get('design_method')]
    return sha('\x1f'.join((p or '').strip() for p in parts))


def refresh_case_hash(case_id):
    c = one('SELECT * FROM %s WHERE id=?' % t('qt_cases'), (case_id,))
    if not c:
        return ''
    h = case_hash(c)
    run('UPDATE %s SET content_hash=?, updated_at=? WHERE id=?' % t('qt_cases'), (h, now(), case_id))
    return h


def case_by_id(case_id):
    return one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % t('qt_cases'), (case_id,))


def swcode_owner(code, exclude_transfer_id=0):
    """软件版本编号全公司唯一：返回占用它的转测单与任务。"""
    code = (code or '').strip()
    if not code:
        return None
    row = one('SELECT * FROM %s WHERE software_version_code=?' % t('qt_transfers'), (code,))
    if row and int(row['id']) != int(exclude_transfer_id or 0):
        return row
    return None


def req_links(req_id, include_deleted=False):
    sql = ('SELECT l.*, c.code AS case_code, c.title AS case_title, c.priority, c.case_type, '
           'c.test_env, c.precondition, c.steps, c.expected, c.content_hash AS live_hash, '
           'c.status AS case_status, c.product_code, c.module '
           'FROM %s l JOIN %s c ON c.id=l.case_id '
           'WHERE l.requirement_id=?' % (t('qt_req_case_links'), t('qt_cases'))) + ('' if include_deleted else ' AND l.deleted_at IS NULL')
    rows = q(sql + ' ORDER BY l.id', (req_id or 0,))
    for r in rows:
        r['drift'] = bool(r.get('content_hash')) and (r.get('content_hash') != (r.get('live_hash') or ''))
    return rows


def link_baseline(req_id, case_id, actor=''):
    c = case_by_id(case_id)
    if not c:
        return False, '基础用例不存在'
    if (c.get('case_kind') or '') != 'baseline':
        return False, '只能引用基础用例'
    old = one('SELECT * FROM %s WHERE requirement_id=? AND case_id=?' % t('qt_req_case_links'),
              (req_id, case_id))
    if old:
        run('UPDATE %s SET deleted_at=NULL, content_hash=?, link_source="design", created_by=?, created_at=? '
            'WHERE id=?' % t('qt_req_case_links'),
            (c.get('content_hash') or case_hash(c), actor, now(), old['id']))
        return True, ''
    run('INSERT INTO %s(requirement_id, case_id, link_source, content_hash, created_by, created_at) '
        'VALUES (?,?,?,?,?,?)' % t('qt_req_case_links'),
        (req_id, case_id, 'design', c.get('content_hash') or case_hash(c), actor, now()))
    return True, ''


def unlink_baseline(req_id, case_id):
    run('UPDATE %s SET deleted_at=? WHERE requirement_id=? AND case_id=? AND deleted_at IS NULL'
        % t('qt_req_case_links'), (now(), req_id, case_id))


def relock_links(req_id, case_ids, actor=''):
    """重新锁定引用：按当前基础用例内容刷新指纹。"""
    for cid in case_ids or []:
        c = case_by_id(cid)
        if not c:
            continue
        run('UPDATE %s SET content_hash=?, created_by=? WHERE requirement_id=? AND case_id=? AND deleted_at IS NULL'
            % t('qt_req_case_links'), (c.get('content_hash') or case_hash(c), actor, req_id, cid))


def baseline_cases(product_code='', module='', keyword='', include_disabled=False):
    """兼容旧调用名；v17.9 起返回全部公共用例，不再按 case_kind 过滤。"""
    return library_cases(product_code=product_code, module=module, keyword=keyword,
                         include_disabled=include_disabled)


def option_values(field, defaults, limit=None):
    """字段建议值：固定默认 + 库内已出现的自由填写值，去重保序。

    用例分类、测试环境、测试方法不再限制为固定枚举；页面用 datalist 给建议，
    数据库里真实出现过的值继续作为筛选项，保证既能自由填又能检索。
    """
    allowed = ('case_type', 'test_env', 'design_method')
    if field not in allowed:
        raise ValueError('不支持的用例字段：%s' % field)
    values = [x for x in defaults if x]
    try:
        rows = q('SELECT DISTINCT %s AS v FROM %s WHERE campaign_id=0 AND deleted_at IS NULL '
                 'AND COALESCE(%s,"")<>"" ORDER BY %s' % (field, t('qt_cases'), field, field))
        for row in rows:
            value = (row.get('v') or '').strip()
            if value and value not in values:
                values.append(value)
    except Exception:
        pass
    return values if limit is None else values[:limit]


def case_type_options():
    return option_values('case_type', CASE_TYPE_DEFAULTS)


def test_env_options():
    return option_values('test_env', TEST_ENV_DEFAULTS)


def design_method_options():
    return option_values('design_method', DESIGN_METHOD_DEFAULTS)


def _library_case_where(product_code='', module='', keyword='', include_disabled=False,
                        demand_filter='', module_id=0, case_type='', test_env='', completeness=''):
    """用例库统一筛选条件，列表和统计共用，避免两套口径越跑越偏。"""
    steps_blank = "COALESCE(TRIM(c.steps, ' ' || char(9) || char(10) || char(13)), '')=''"
    expected_blank = "COALESCE(TRIM(c.expected, ' ' || char(9) || char(10) || char(13)), '')=''"
    where = ['c.campaign_id=0', 'c.deleted_at IS NULL']
    args = []
    if product_code == '__blank__':
        where.append('COALESCE(c.product_code,"")=""')
    elif product_code:
        where.append('COALESCE(c.product_code,"")=?')
        args.append(product_code)
    if module_id:
        where.append('c.module_id=?')
        args.append(int(module_id))
    elif module:
        where.append('COALESCE(m.name, c.module, "")=?')
        args.append(module)
    if case_type:
        where.append('COALESCE(c.case_type,"")=?')
        args.append(case_type)
    if test_env:
        where.append('COALESCE(c.test_env,"")=?')
        args.append(test_env)
    if keyword:
        # v17.9.37.0：转义 % / _，避免搜一个 % 把整库拉回来；ESCAPE 子句由 like_any 统一加。
        _kc, _ka = listkit.like_any(keyword, [
            'c.title', 'c.code', 'COALESCE(c.ref_code,"")', 'COALESCE(c.demand_no,"")',
            'COALESCE(r.title,"")', 'COALESCE(m.name,c.module,"")', 'COALESCE(c.steps,"")',
            'COALESCE(c.expected,"")', 'COALESCE(c.precondition,"")'])
        where.append(_kc)
        args += _ka
    if demand_filter == 'yes':
        where.append('(c.requirement_id>0 OR COALESCE(c.demand_no,"")<>"")')
    elif demand_filter == 'no':
        where.append('c.requirement_id=0 AND COALESCE(c.demand_no,"")=""')
    if not include_disabled:
        where.append('COALESCE(c.status,"active")="active"')
    if completeness == 'missing':
        where.append('(%s OR %s)' % (steps_blank, expected_blank))
    elif completeness == 'complete':
        where.append('(NOT (%s) AND NOT (%s))' % (steps_blank, expected_blank))
    elif completeness == 'skeleton':
        where.append('(%s AND %s)' % (steps_blank, expected_blank))
    return ' AND '.join(where), args


def library_cases(product_code='', module='', keyword='', include_disabled=False, demand_filter='',
                  module_id=0, case_type='', test_env='', completeness='', limit=None, offset=0,
                  order='module'):
    """用例总库：campaign_id=0 的全部有效用例，不区分基础/需求。

    completeness 在 SQL 层过滤；limit/offset 用于列表分页，导出和批量操作可传 None 取全量。
    """
    where, args = _library_case_where(product_code, module, keyword, include_disabled,
                                      demand_filter, module_id, case_type, test_env, completeness)
    sql = ('SELECT c.*, COALESCE(m.name, c.module, "") AS module_name, '
           'COALESCE(NULLIF(c.demand_no,""), r.demand_no, "") AS demand_no_show, '
           'COALESCE(r.title, "") AS demand_title, '
           'CASE WHEN c.requirement_id>0 OR COALESCE(c.demand_no,"")<>"" THEN 1 ELSE 0 END AS has_demand '
           'FROM %s c LEFT JOIN %s m ON m.id=c.module_id '
           'LEFT JOIN %s r ON r.id=c.requirement_id '
           'WHERE %s' % (t('qt_cases'), t('qt_modules'), t('qt_requirements'), where))
    if order == 'recent':
        sql += ' ORDER BY c.id DESC'
    else:
        sql += ' ORDER BY COALESCE(m.sort,999999), COALESCE(m.name,c.module,""), c.code'
    args = list(args)
    if limit is not None:
        sql += ' LIMIT ? OFFSET ?'
        args += [max(0, int(limit)), max(0, int(offset or 0))]
    return q(sql, tuple(args))


def library_case_stats(product_code='', module='', keyword='', include_disabled=False,
                       demand_filter='', module_id=0, case_type='', test_env=''):
    """当前筛选下的总数、待补全数、仅标题数；一次 SQL 完成，供列表分页和底部汇总。"""
    where, args = _library_case_where(product_code, module, keyword, include_disabled,
                                      demand_filter, module_id, case_type, test_env)
    steps_blank = "COALESCE(TRIM(c.steps, ' ' || char(9) || char(10) || char(13)), '')=''"
    expected_blank = "COALESCE(TRIM(c.expected, ' ' || char(9) || char(10) || char(13)), '')=''"
    sql = ('SELECT COUNT(*) AS total, '
           'COALESCE(SUM(CASE WHEN %s OR %s THEN 1 ELSE 0 END),0) AS missing, '
           'COALESCE(SUM(CASE WHEN %s AND %s THEN 1 ELSE 0 END),0) AS skeleton '
           'FROM %s c LEFT JOIN %s m ON m.id=c.module_id '
           'LEFT JOIN %s r ON r.id=c.requirement_id WHERE %s'
           % (steps_blank, expected_blank, steps_blank, expected_blank,
              t('qt_cases'), t('qt_modules'), t('qt_requirements'), where))
    row = one(sql, tuple(args)) or {}
    return {'total': int(row.get('total') or 0),
            'missing': int(row.get('missing') or 0),
            'skeleton': int(row.get('skeleton') or 0)}


def module_list(product_code='', include_disabled=False):
    sql = 'SELECT * FROM %s' % t('qt_modules')
    args = []
    where = []
    if product_code:
        where.append('(COALESCE(product_code,"")=? OR COALESCE(product_code,"")="")')
        args.append(product_code)
    if not include_disabled:
        where.append('COALESCE(status,"active")="active"')
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    return q(sql + ' ORDER BY sort, name', tuple(args))


def module_by_id(mid):
    return one('SELECT * FROM %s WHERE id=?' % t('qt_modules'), (int(mid or 0),))


def module_by_name(name, product_code=''):
    name = (name or '').strip()
    if not name:
        return None
    return one('SELECT * FROM %s WHERE name=? AND (COALESCE(product_code,"")=? OR COALESCE(product_code,"")="") '
               'ORDER BY id LIMIT 1' % t('qt_modules'), (name, product_code or ''))


def ensure_module(name, actor='system', product_code='', approved_by=''):
    name = (name or '').strip()[:80] or '未分模块'
    row = module_by_name(name, product_code)
    if row:
        return int(row['id'])
    mid = run('INSERT INTO %s(name, product_code, status, sort, created_by, approved_by, created_at, approved_at) '
              'VALUES (?,?,?,?,?,?,?,?)' % t('qt_modules'),
              (name, product_code or '', 'active', 0, actor, approved_by or actor, now(), now()))
    return int(mid)


def save_module(form, module_id=0, actor=''):
    """管理员维护模块字典；改名同步刷新用例上的冗余显示文本。"""
    name = (form.get('name') or '').strip()[:80]
    if not name:
        return 0, '模块名称必填'
    product_code = (form.get('product_code') or '').strip()
    sort = form.get('sort') or 0
    try:
        sort = int(sort)
    except (TypeError, ValueError):
        sort = 0
    mid = int(module_id or 0)
    old = module_by_id(mid) if mid else None
    if old:
        other = one('SELECT * FROM %s WHERE name=? AND COALESCE(product_code,"")=? AND id<>?'
                    % t('qt_modules'), (name, product_code, mid))
        if other:
            return 0, '同产品下已有同名模块'
        run('UPDATE %s SET name=?, product_code=?, sort=?, approved_by=?, approved_at=? WHERE id=?'
            % t('qt_modules'), (name, product_code, sort, actor, now(), mid))
        run('UPDATE %s SET module=? WHERE module_id=?' % t('qt_cases'), (name, mid))
        return mid, ''
    other = one('SELECT * FROM %s WHERE name=? AND COALESCE(product_code,"")=?'
                % t('qt_modules'), (name, product_code))
    if other:
        return int(other['id']), ''
    mid = run('INSERT INTO %s(name, product_code, status, sort, created_by, approved_by, created_at, approved_at) '
              'VALUES (?,?,?,?,?,?,?,?)' % t('qt_modules'),
              (name, product_code, 'active', sort, actor, actor, now(), now()))
    return int(mid), ''


def request_module(form, actor=''):
    """普通成员提交模块申请，进入待管理员确认状态。"""
    name = (form.get('name') or '').strip()[:80]
    if not name:
        return 0, '模块名称必填'
    product_code = (form.get('product_code') or '').strip()
    row = one('SELECT * FROM %s WHERE name=? AND COALESCE(product_code,"")=?'
              % t('qt_modules'), (name, product_code))
    if row:
        status = (row.get('status') or '').strip()
        if status == 'pending':
            return int(row['id']), '该模块已在等待管理员确认，请勿重复提交'
        return int(row['id']), '同名模块已存在，无需重复申请'
    mid = run('INSERT INTO %s(name, product_code, status, sort, created_by, approved_by, created_at, approved_at) '
              'VALUES (?,?,?,?,?,?,?,?)' % t('qt_modules'),
              (name, product_code, 'pending', 0, actor, '', now(), ''))
    return int(mid), ''


def decide_module(module_id, decision, actor=''):
    """管理员确认或驳回模块申请；只有待确认状态可以处理。"""
    row = module_by_id(module_id)
    if not row:
        return False, '模块不存在'
    if (row.get('status') or '') != 'pending':
        return False, '只有待确认的模块申请可以审批'
    if decision == 'approve':
        run('UPDATE %s SET status=?, approved_by=?, approved_at=? WHERE id=?'
            % t('qt_modules'), ('active', actor, now(), int(module_id)))
        return True, '模块「%s」已启用' % (row.get('name') or '')
    if decision == 'reject':
        run('UPDATE %s SET status=?, approved_by=?, approved_at=? WHERE id=?'
            % t('qt_modules'), ('rejected', actor, now(), int(module_id)))
        return True, '模块「%s」已驳回' % (row.get('name') or '')
    return False, '审批动作无效'


def toggle_module(module_id, actor=''):
    row = module_by_id(module_id)
    if not row:
        return False, '模块不存在'
    status = 'disabled' if (row.get('status') or 'active') == 'active' else 'active'
    run('UPDATE %s SET status=?, approved_by=?, approved_at=? WHERE id=?'
        % t('qt_modules'), (status, actor, now(), int(module_id)))
    return True, ''


def case_module_name(case):
    if not case:
        return ''
    mid = int(case.get('module_id') or 0)
    if mid:
        m = module_by_id(mid)
        if m:
            return m.get('name') or ''
    return (case.get('module') or '').strip()


def _migrate_case_model():
    """v17.9.0.0 一次性归一：模块字典、module_id、需求引用复制。

    幂等：用 qt_settings 标记。旧表/旧列保留，代码不再依赖。
    """
    marker = one('SELECT value FROM %s WHERE key="v17_9_case_unify"' % t('qt_settings'))
    if marker and (marker.get('value') or '') == 'done':
        return
    con = db()
    # 1) 现有模块去重进字典。需求模块也纳入，保证需求用例有可选值。
    try:
        for row in con.execute('SELECT DISTINCT module FROM %s WHERE COALESCE(module,"")<>""'
                               % t('qt_requirements')).fetchall():
            ensure_module(row[0], actor='migration')
        for row in con.execute('SELECT DISTINCT module FROM %s WHERE campaign_id=0 AND COALESCE(module,"")<>""'
                               % t('qt_cases')).fetchall():
            ensure_module(row[0], actor='migration')
    except Exception:
        pass
    ensure_module('未分模块', actor='migration')
    # 2) 回填 module_id；需求用例模块为空时继承需求模块。
    for c in q('SELECT * FROM %s WHERE campaign_id=0 AND deleted_at IS NULL' % t('qt_cases')):
        name = (c.get('module') or '').strip()
        if not name and int(c.get('requirement_id') or 0):
            req = one('SELECT module FROM %s WHERE id=?' % t('qt_requirements'), (int(c['requirement_id']),))
            name = (req.get('module') or '').strip() if req else ''
        if not name:
            name = '未分模块'
        mid = ensure_module(name, actor='migration')
        run('UPDATE %s SET module_id=?, module=? WHERE id=?' % t('qt_cases'), (mid, name, int(c['id'])))
    # 3) 旧引用复制为需求下的普通用例，然后软删引用。
    links = q('SELECT * FROM %s WHERE deleted_at IS NULL' % t('qt_req_case_links'))
    for link in links:
        req = one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % t('qt_requirements'),
                  (int(link['requirement_id']),))
        src = case_by_id(int(link['case_id']))
        if not req or not src:
            continue
        exists = one('SELECT id FROM %s WHERE campaign_id=0 AND requirement_id=? AND deleted_at IS NULL '
                     'AND (COALESCE(ref_code,"")=? AND COALESCE(ref_code,"")<>"" OR title=?) '
                     'ORDER BY id LIMIT 1' % t('qt_cases'),
                     (int(req['id']), src.get('code') or '', src.get('title') or ''))
        if exists:
            run('UPDATE %s SET deleted_at=? WHERE id=?' % t('qt_req_case_links'), (now(), int(link['id'])))
            continue
        locked = 'draft'
        try:
            dcon = get_plugin_db('demand_order')
            drow = dcon.execute('SELECT test_plan_locked_at FROM demand_order_orders WHERE no=?',
                                (req.get('demand_no') or '',)).fetchone()
            if drow and (drow['test_plan_locked_at'] or '').strip():
                locked = 'locked'
        except Exception:
            pass
        module_id = int(src.get('module_id') or 0) or ensure_module(src.get('module') or '未分模块', 'migration')
        new_id = run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, '
                     'case_type, test_env, precondition, steps, expected, design_method, design_status, '
                     'case_kind, demand_no, demand_id, review_status, product_code, module, module_id, '
                     'maintainer, status, origin, origin_case_id, content_hash, created_at, updated_at) '
                     'VALUES (0,?,?,?,?,0,?,?,?,?,?,?,?,?,"requirement",?,?,"draft",?,?,?,?,"active","ref_migrate",?,?,?,?)'
                     % t('qt_cases'),
                     (next_code('case'), src.get('code') or '', src.get('title') or '', int(req['id']),
                      src.get('priority') or '中', src.get('case_type') or '', src.get('test_env') or '',
                      src.get('precondition') or '', src.get('steps') or '', src.get('expected') or '',
                      src.get('design_method') or '', locked, req.get('demand_no') or '',
                      int(req.get('demand_id') or 0), src.get('product_code') or '',
                      src.get('module') or '未分模块', module_id, src.get('maintainer') or '',
                      int(link['case_id']), src.get('content_hash') or case_hash(src), now(), now()))
        refresh_case_hash(int(new_id))
        run('UPDATE %s SET deleted_at=? WHERE id=?' % t('qt_req_case_links'), (now(), int(link['id'])))
    # 4) 旧基础用例不再被“锁定”语义卡住；需求用例保持原状态。
    try:
        con.execute('UPDATE %s SET design_status="draft" WHERE campaign_id=0 AND requirement_id=0 '
                    'AND COALESCE(demand_no,"")="" AND design_status="locked"' % t('qt_cases'))
    except Exception:
        pass
    # 5) 旧数据标题里残留的“基础用例 / 基础回归”统一改名，避免改造后页面仍出现旧概念。
    try:
        con.execute('UPDATE %s SET title=REPLACE(REPLACE(title,"基础回归","回归"),"基础用例","公共用例") '
                    'WHERE deleted_at IS NULL AND (title LIKE "%%基础回归%%" OR title LIKE "%%基础用例%%")'
                    % t('qt_cases'))
    except Exception:
        pass
    run('INSERT OR REPLACE INTO %s(key, value) VALUES ("v17_9_case_unify","done")' % t('qt_settings'), ())
    con.commit()



def suites(product_code=''):
    sql = 'SELECT * FROM %s' % t('qt_case_suites')
    args = ()
    if product_code:
        sql += ' WHERE COALESCE(product_code,"")=? OR COALESCE(product_code,"")=""'
        args = (product_code,)
    rows = q(sql + ' ORDER BY id', args)
    for s in rows:
        s['case_count'] = len(q('SELECT id FROM %s WHERE suite_id=?' % t('qt_case_suite_items'),
                                (s['id'],)))
    return rows


def suite_cases(suite_id):
    return q('SELECT c.* FROM %s i JOIN %s c ON c.id=i.case_id '
             'WHERE i.suite_id=? AND c.deleted_at IS NULL ORDER BY i.seq, i.id'
             % (t('qt_case_suite_items'), t('qt_cases')), (suite_id,))


def next_suite_code():
    rows = q('SELECT code FROM %s' % t('qt_case_suites'))
    mx = 0
    for r in rows:
        tail = (r.get('code') or '')[-3:]
        if tail.isdigit():
            mx = max(mx, int(tail))
    return 'BS-%03d' % (mx + 1)


def add_suite_to_round(rid, suite_id):
    """把套件成员挂到轮次的增补清单（qt_iter_cases），按已存在幂等。"""
    r = one('SELECT * FROM %s WHERE id=?' % t('qt_rounds'), (rid,))
    if not r:
        return 0
    added = 0
    for c in suite_cases(suite_id):
        ex = one('SELECT 1 FROM %s WHERE round_id=? AND case_id=?' % t('qt_iter_cases'),
                 (rid, c['id']))
        if ex:
            continue
        run('INSERT INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
            % t('qt_iter_cases'), (rid, c['id'], now()))
        added += 1
    return added


def transfer_confirm(rid):
    tr = transfer_of(rid) or {}
    st = (tr.get('confirm_status') or '').strip()
    return st or '已接收'


def round_ready(rid):
    """只有转测单已完成双确认，轮次才允许执行。"""
    return transfer_confirm(rid) == '已接收'


def defect_version_options(limit=60):
    """缺陷“解决版本”候选：测试任务目标版本 + 转测软件版本 + 缺陷发现版本（去重、新的在前）。"""
    vals = []
    for table, col in (('qt_campaigns', 'target_version'),
                       ('qt_transfers', 'software_version_code'),
                       ('qt_defects', 'found_version')):
        try:
            rows = q("SELECT DISTINCT %s AS v FROM %s WHERE COALESCE(%s,'')<>''"
                     % (col, t(table), col))
        except Exception:
            continue
        for r in rows:
            v = (r.get('v') or '').strip()
            if v and v not in vals:
                vals.append(v)
    vals.sort(reverse=True)
    return vals[:limit]


def log_defect_event(defect_id, action, from_status='', to_status='', note='', actor='', actor_name=''):
    """缺陷流转留痕（谁、何时、从哪到哪、一句话）。失败不影响主流程。"""
    try:
        run('INSERT INTO %s(defect_id, action, from_status, to_status, note, actor, actor_name, created_at) '
            'VALUES (?,?,?,?,?,?,?,?)' % t('qt_defect_events'),
            (int(defect_id), action or '', from_status or '', to_status or '', (note or '')[:500],
             actor or '', actor_name or '', now()))
        return True
    except Exception:
        return False


def close_by_bug_no(bug_no, reason, note, actor='', actor_name='', resolution_code=''):
    """按原缺陷号关闭（转需求/转任务自动收尾用）。已关闭的不重复关，返回是否真的关了。

    v17.9.40.1：关闭原因收敛为三类，转出类统一记「转出」，具体转成了什么放结论码。
    """
    bug_no = (bug_no or '').strip()
    if not bug_no:
        return False
    row = one('SELECT id, status, COALESCE(resolution_code,"") AS rc FROM %s WHERE bug_no=?' % t('qt_defects'),
              (bug_no,))
    if not row:
        return False
    if (row.get('status') or '') == '已关闭':
        return False
    closed = DEFECT_CLOSE_REASON_LEGACY.get((reason or '').strip(), reason or '转出')
    code = (resolution_code or row.get('rc') or '').strip()
    if (reason or '').strip() in ('转需求', '转任务'):
        code = (reason or '').strip()
    run('UPDATE %s SET status=?, closed_reason=?, resolution_code=?, verified_by=?, verified_by_name=?,'
        ' verified_at=?, updated_at=? WHERE id=?' % t('qt_defects'),
        ('已关闭', closed, code, actor or '', actor_name or '', now(), now(), int(row['id'])))
    log_defect_event(int(row['id']), 'close', row.get('status') or '', '已关闭',
                     '%s%s' % (closed, ('：' + note) if note else ''), actor, actor_name)
    return True


# ---------------- 独立测试（v17.9.54.0） ----------------
# 场景：需求/缺陷没有可用的版本转测通道（未纳入版本规划、版本已发布、创新预研），
# 测试人员有余力时单独开一次验证任务。独立测试只出“验证结论”，不进版本发布门禁。
TASK_KIND_VERSION = '版本转测'
TASK_KIND_INDEPENDENT = '独立测试'


def task_kind_of(camp):
    """任务类型：老库没这列、或值为空时一律按版本转测，保证历史任务行为完全不变。"""
    kind = (camp or {}).get('task_kind') or ''
    return kind if kind in (TASK_KIND_VERSION, TASK_KIND_INDEPENDENT) else TASK_KIND_VERSION


def is_independent_task(camp):
    return task_kind_of(camp) == TASK_KIND_INDEPENDENT


def create_independent_campaign(operator, product_code, subject, owner, start_date='', end_date='',
                                description='', focus_points='', scope_note=''):
    """建一个独立测试任务 + 首轮 + 已确认的测试单。返回 (cid, rid)。

    与版本转测的区别只有三处，全部落在字段上，不新增流程：
      1. target_version 留空：不参与任何版本维度统计与发布门禁；
      2. 不写 software_version_code：不占用全公司唯一的软件版本编号；
      3. 测试单直接置「已接收」：没有研发转测环节，不需要研发会签与测试接测。
    """
    operator = (operator or '').strip()
    product_code = (product_code or '').strip()
    subject = (subject or '').strip()
    owner = (owner or operator).strip()
    ts = now()
    stamp = datetime.now().strftime('%Y%m%d')
    seq = scalar('SELECT COUNT(*) FROM %s WHERE task_kind=? AND created_at LIKE ?'
                 % t('qt_campaigns'), (TASK_KIND_INDEPENDENT, stamp + '%')) + 1
    name = '独立测试 · %s-%02d' % (stamp, seq)
    cid = run('INSERT INTO %s(name, product_code, target_version, owner, description, plan_release_date, '
              'status, created_by, created_at, updated_at, software_version_code, task_kind, subject) '
              'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)' % t('qt_campaigns'),
              (name, product_code, '', owner, description or subject, '', 'active', operator, ts, ts,
               '', TASK_KIND_INDEPENDENT, subject))
    rid = run('INSERT INTO %s(campaign_id, name, description, iteration_no, version_no, is_release, '
              'start_date, end_date, status, created_by, created_at, updated_at) '
              'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)' % t('qt_rounds'),
              (cid, '%s 独立验证' % (subject or name), '独立测试：无版本转测，直接验证', 1, '', 0,
               start_date or '', end_date or '', '准备中', operator, ts, ts))
    # 测试单：字段复用转测单，状态直接「已接收」，并把会签栏位写清“免会签”留痕。
    run('INSERT INTO %s(round_id, software_version_code, product_manager, test_manager, new_features, '
        'new_feature_note, focus_points, basic_features, confirm_status, dev_confirm_by, dev_confirm_at, '
        'test_accept_by, test_accept_at, updated_by, updated_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % t('qt_transfers'),
        (rid, '', '', owner, '', scope_note or subject, focus_points or '', '',
         '已接收', '独立测试·免会签', ts, operator, ts, operator, ts))
    return cid, rid


def create_independent_round(campaign_id, description='', start_date='', end_date='',
                             focus_points='', operator=''):
    """独立测试再开一轮验证（复测/补验）：不填版本号，同样免会签。

    独立测试没有版本发布可以“回归”，复测必须在同一任务里新开一轮，
    范围沿用上一轮已纳入的需求与用例，缺陷由调用方再补。
    """
    camp = one('SELECT * FROM %s WHERE id=?' % t('qt_campaigns'), (int(campaign_id),))
    if not camp:
        return 0
    ts = now()
    n = scalar('SELECT COUNT(*) FROM %s WHERE campaign_id=?' % t('qt_rounds'), (int(campaign_id),)) + 1
    subject = (camp.get('subject') or camp.get('name') or '').strip()
    rid = run('INSERT INTO %s(campaign_id, name, description, iteration_no, version_no, is_release, '
              'start_date, end_date, status, created_by, created_at, updated_at) '
              'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)' % t('qt_rounds'),
              (int(campaign_id), '%s 独立验证 第%d轮' % (subject, n), description or '独立测试复测',
               n, '', 0, start_date or '', end_date or '', '准备中', operator, ts, ts))
    run('INSERT INTO %s(round_id, software_version_code, product_manager, test_manager, new_features, '
        'new_feature_note, focus_points, basic_features, confirm_status, dev_confirm_by, dev_confirm_at, '
        'test_accept_by, test_accept_at, updated_by, updated_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % t('qt_transfers'),
        (rid, '', '', (camp.get('owner') or operator), '', description or subject, focus_points or '', '',
         '已接收', '独立测试·免会签', ts, operator, ts, operator, ts))
    # 任务重新回到进行中（上一轮完成时曾置 done）
    run('UPDATE %s SET status="active", updated_at=? WHERE id=?' % t('qt_campaigns'), (ts, int(campaign_id)))
    return rid


def independent_links(round_id):
    return q('SELECT * FROM %s WHERE round_id=? ORDER BY id' % t('qt_task_defect_links'), (int(round_id),))


def round_retests(round_id):
    """本轮复验结论：defect_id → {result, note, by, at}。

    v17.11.4.7：复验结论按轮次落一份，同一缺陷跨轮次不会互相覆盖；缺陷自身那 4 列
    继续当兜底（本轮登记的缺陷本身就属于这一轮，读它等于读本轮）。
    """
    rid = int(round_id or 0)
    if not rid:
        return {}
    out = {}
    for r in q('SELECT defect_id, retest_result, retest_note, retest_by, retest_at '
               'FROM %s WHERE round_id=?' % t('qt_task_defect_links'), (rid,)):
        did = int(r.get('defect_id') or 0)
        if did:
            out[did] = r
    return out


def save_round_retest(campaign_id, round_id, defect_id, defect_round_id, result, note, actor=''):
    """写本轮复验结论。

    - 缺陷本来就属于这一轮（round_id 相等）→ 写缺陷自己的复验列：缺陷只可能属于一轮，
      这里天然就是「本轮」，不必再建关联行、也不动任务归属。
    - 外部带入本轮复验的缺陷 → 写「轮次↔缺陷」关联行，一轮一份，跨轮次互不覆盖。
    """
    rid, did = int(round_id or 0), int(defect_id or 0)
    ts = now()
    if int(defect_round_id or 0) == rid and rid:
        run('UPDATE %s SET retest_result=?, retest_note=?, retest_by=?, retest_at=? WHERE id=?'
            % t('qt_defects'), (result, note or '', actor or '', ts, did))
        return 'defect'
    row = one('SELECT id FROM %s WHERE round_id=? AND defect_id=?'
              % t('qt_task_defect_links'), (rid, did))
    if row:
        run('UPDATE %s SET retest_result=?, retest_note=?, retest_by=?, retest_at=? WHERE id=?'
            % t('qt_task_defect_links'), (result, note or '', actor or '', ts, int(row['id'])))
        return 'link'
    run('INSERT INTO %s(campaign_id, round_id, defect_id, purpose, retest_result, retest_note, '
        'retest_by, retest_at, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)'
        % t('qt_task_defect_links'),
        (int(campaign_id or 0), rid, did, '复验', result, note or '', actor or '', ts,
         actor or '', ts))
    return 'link'


def round_defects(round_id):
    """本轮相关缺陷的唯一口径：本轮登记 + 独立测试复验带入 + 本轮执行挂接的缺陷，含已关闭。

    报告、报告页缺陷卡片、完成轮次自动生成的原始报告都用这一份数据，
    避免“台账里明明有缺陷、报告里写 0 项”的两套说法。
    """
    rid = int(round_id or 0)
    if not rid:
        return []
    ids = set()
    for x in q('SELECT id FROM %s WHERE round_id=?' % t('qt_defects'), (rid,)):
        ids.add(int(x['id']))
    for x in independent_links(rid):
        if x.get('defect_id'):
            ids.add(int(x['defect_id']))
    # 注意：不要用 exec_id 反查本轮——历史数据里同一个执行行被大量缺陷引用，
    # 会把别的轮次/别的任务的缺陷卷进来（实测 round 37 会从 14 条涨到 348 条）。
    if not ids:
        return []
    ids = sorted(ids)
    marks = ','.join('?' * len(ids))
    rows = q('SELECT d.*, COALESCE(NULLIF(d.product_code,""), NULLIF(c.product_code,""), '
             'NULLIF(cs.product_code,""), "") AS prod_code FROM %s d '
             'LEFT JOIN %s c ON c.id=d.campaign_id LEFT JOIN %s cs ON cs.id=d.case_id '
             'WHERE d.id IN (%s) ORDER BY d.id'
             % (t('qt_defects'), t('qt_campaigns'), t('qt_cases'), marks), tuple(ids))
    for x in rows:
        x['display_no'] = x.get('bug_no') or defect_no(x)
    return rows


def link_independent_defect(campaign_id, round_id, defect_id, bug_no='', purpose='复验',
                            exec_case_id=0, actor=''):
    """把缺陷纳入本次独立测试验证。只加关联，不改缺陷原归属与原任务证据。"""
    row = one('SELECT id FROM %s WHERE round_id=? AND defect_id=?'
              % t('qt_task_defect_links'), (int(round_id), int(defect_id)))
    if row:
        if exec_case_id:
            run('UPDATE %s SET exec_case_id=? WHERE id=?' % t('qt_task_defect_links'),
                (int(exec_case_id), int(row['id'])))
        return int(row['id'])
    return run('INSERT INTO %s(campaign_id, round_id, defect_id, bug_no, purpose, exec_case_id, '
               'created_by, created_at) VALUES (?,?,?,?,?,?,?,?)' % t('qt_task_defect_links'),
               (int(campaign_id), int(round_id), int(defect_id), bug_no or '', purpose or '复验',
                int(exec_case_id or 0), actor or '', now()))


def verify_independent_defects(round_id, conclusion, actor='', actor_name=''):
    """独立测试完成时回写缺陷验证事实。

    通过：写 verified_round/verified_by/at，未关闭的直接按「验证通过」关闭并留痕；
    不通过：回到待修复并留痕，已关闭的不翻旧结论；有条件通过/其它：只记关联结论。
    """
    out = {'passed': 0, 'failed': 0, 'skipped': 0}
    ok = conclusion in ('通过', '有条件通过')
    ts = now()
    for link in independent_links(round_id):
        d = one('SELECT * FROM %s WHERE id=?' % t('qt_defects'), (int(link['defect_id']),))
        if not d:
            out['skipped'] += 1
            continue
        status = (d.get('status') or '').strip()
        result = ''
        if ok:
            run('UPDATE %s SET verified_round=?, verified_by=?, verified_by_name=?, verified_at=?, '
                'updated_at=? WHERE id=?' % t('qt_defects'),
                (int(round_id), actor or '', actor_name or '', ts, ts, int(d['id'])))
            if status != '已关闭':
                run('UPDATE %s SET status="已关闭", closed_reason="验证通过", '
                    'resolution_code=COALESCE(NULLIF(resolution_code,""),"已解决"), '
                    'verified_round=?, verified_by=?, verified_by_name=?, verified_at=?, updated_at=? '
                    'WHERE id=?' % t('qt_defects'),
                    (int(round_id), actor or '', actor_name or '', ts, ts, int(d['id'])))
                log_defect_event(int(d['id']), 'close', status, '已关闭',
                                 '独立测试 #%s 验证通过' % round_id, actor, actor_name)
            result = '通过'
            out['passed'] += 1
        elif conclusion == '不通过':
            if status and status != '已关闭':
                run('UPDATE %s SET status="待修复", updated_at=? WHERE id=?' % t('qt_defects'),
                    (ts, int(d['id'])))
                log_defect_event(int(d['id']), 'back', status, '待修复',
                                 '独立测试 #%s 复验不通过' % round_id, actor, actor_name)
            result = '不通过'
            out['failed'] += 1
        else:
            result = '未判定'
            out['skipped'] += 1
        run('UPDATE %s SET result=?, verified_at=?, note=COALESCE(NULLIF(note,""),?) WHERE id=?'
            % t('qt_task_defect_links'), (result, ts, '独立测试结论：%s' % (conclusion or '未判定'),
                                          int(link['id'])))
    return out


def independent_verify_rows(campaign_ids=None):
    """按需求批量查“是否已有独立验证结论”，给版本页做只读提示。"""
    ids = [int(x) for x in (campaign_ids or []) if str(x).isdigit()]
    if not ids:
        return {}
    out = {}
    marks = ','.join('?' * len(ids))
    for row in q('SELECT r.campaign_id, r.demand_id, c.name, c.subject, rd.status, rd.conclusion, '
                 'rd.completed_at FROM %s r JOIN %s c ON c.id=r.campaign_id '
                 'LEFT JOIN %s rd ON rd.id=(SELECT MAX(id) FROM %s WHERE campaign_id=r.campaign_id) '
                 'WHERE r.campaign_id IN (%s) AND r.demand_id>0 AND r.deleted_at IS NULL '
                 'AND COALESCE(c.task_kind,"")=?' % (t('qt_requirements'), t('qt_campaigns'),
                                                     t('qt_rounds'), t('qt_rounds'), marks),
                 tuple(ids) + (TASK_KIND_INDEPENDENT,)):
        key = int(row['demand_id'])
        prev = out.get(key)
        if prev is None or int(row['campaign_id']) > int(prev.get('campaign_id') or 0):
            out[key] = row
    return out
