# -*- coding: utf-8 -*-
"""部门测试管理（dept_testing）· v17.2 原生移植版。

源头是独立运行一个月的「版本测试系统」（FastAPI + Vue3），本插件把它按平台插件规范原生重写：
  - 不再 iframe / sidecar / 独立账号，直接用平台 Flask + sqlite3 + 平台登录会话；
  - 数据落 app/data/dept_testing.db：qt_* 为业务表，dt_batches / dt_items 为跨插件契约投影表；
  - 需求工单、版本规划照旧读 dt_batches / dt_items，接口不变；
  - 四步标准流程：需求文档 → 转测单 → 用例执行 → 测试报告（解析回填）。

v17.4 起补齐独立项目的测试产物归档、追溯矩阵、批量维护、彻底删除/回收站、执行附件多文件与删除、
五类分析报表、Word 报告导出、使用反馈。v17.4.3 起恢复旧系统版本发布说明、总体报告自动归档、
用例多人会签、测试资产全局维护与跨任务追溯，并补回白皮书、标准模板下载与部门测试数据包导出。
仍不移植：定时备份调度、多机部署；账号与平台全量备份由平台承接。
"""
from .routes import blueprint

manifest = {
    'id': 'dept_testing',
    'name': '部门测试管理',
    'icon': '🧪',
    'group': '业务插件',
    'core': False,
    'version': '17.9.24.0',
    'min_role': 'user',
    'description': ('部门测试管理（精简版）：转测单双确认 → 执行用例 → 缺陷跟踪 → 结论写回。'
                    '用例统一为公共用例库，需求关联可选；与需求工单、版本规划共用同一套数据源'),
    'endpoint': 'dept_testing.home',
    'url_prefix': '/dept_testing',
    'source': 'external',
    'data': {'mode': 'own_db'},
    'tables': [
        'dt_batches', 'dt_items',
        'qt_campaigns', 'qt_rounds', 'qt_requirements', 'qt_points', 'qt_cases',
        'qt_iter_reqs', 'qt_iter_cases', 'qt_iter_exclusions', 'qt_executions', 'qt_exec_attachments',
        'qt_transfers', 'qt_reports', 'qt_defects', 'qt_defect_mutes', 'qt_members', 'qt_settings', 'qt_migrations',
        'qt_case_reviewers', 'qt_case_review_logs', 'qt_artifacts', 'qt_feedbacks',
        'qt_release_note_drafts',
        'qt_req_case_links', 'qt_case_suites', 'qt_case_suite_items', 'qt_transfer_changes',
        'qt_task_defect_links',
    ],
    'menu': [
        {'name': '质量总览', 'endpoint': 'dept_testing.home', 'icon': '🏠'},
        {'name': '测试任务', 'endpoint': 'dept_testing.tasks', 'icon': '🧪'},
        {'name': '用例库', 'endpoint': 'dept_testing.assets', 'icon': '📚'},
        {'name': '缺陷', 'endpoint': 'dept_testing.defects', 'icon': '🐞'},
        {'name': '设置', 'endpoint': 'dept_testing.settings', 'icon': '⚙️'},
    ],
    'openapi': 1,
    'data_open': {
        'ai_readable': True,
        'tables': [
            'qt_campaigns', 'qt_rounds', 'qt_requirements', 'qt_points',
            'qt_cases', 'qt_req_case_links', 'qt_case_suites', 'qt_case_suite_items', 'qt_executions', 'qt_defects', 'dt_batches',
        ],
        'description': (
            'qt_campaigns 一行=一个转测任务（name 任务名，product_code 产品，target_version 目标版本，owner 负责人，'
            'status active/archived）；qt_rounds 一行=一个迭代版本（campaign_id 所属任务，version_no 版本号，'
            'iteration_no 第几轮，status 准备中/测试中/已完成/已归档，conclusion 结论）；'
            'qt_requirements 一行=一条测试需求（code 编号，title，priority 高/中/低，demand_no 平台需求工单号，'
            'source 新增设计/回归缺陷/基线功能）；qt_points 一行=一个测试点（requirement_id 所属需求）；'
            'qt_cases 一行=一条用例（code 用例编号，ref_code 第三方编号，requirement_id，point_id，'
            'review_status draft/reviewing/approved/rejected）；qt_executions 一行=一个迭代内一条用例的执行结果'
            '（round_id+case_id 唯一，result pass/fail/blocked/notrun，bug_no 缺陷号或禅道链接，executor 执行人）；'
            'qt_defects 一行=一个缺陷（description 描述，zentao_url 禅道链接，status 待修复/修复中/待验证(内部码已解决)/已关闭/挂起）；'
            'dt_batches 一行=一个迭代在平台侧的批次投影（batch_no 批次号，version_no 版本号，product_code，'
            'status 待测试/测试中/测试完成/已作废，round_id 对应迭代，total/passed/failed/blocked 为需求条数口径），'
            '需求工单与版本规划跨插件只读这张表'
        ),
    },
}
