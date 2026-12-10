# -*- coding: utf-8 -*-
"""需求工单（demand_order）· v17.1 收敛版

只负责：需求录入 → 评审 → 方案与验收标准 → 测试方案（用例/测试方法）→ 业务验收 → 需求闭环确认。
不负责：版本排期、WBS 任务分解、构建/冒烟/转测、测试执行、版本发布。

状态不是本插件手动点出来的：
- 评审通过 → 已立项（内部 待方案）
- 方案锁定 → 待测试方案（内部 待测试方案，指定测试方案确认人）
- 测试方案锁定 → 待排版本（内部 方案已定）
- 版本进入开发中 → 交付中
- 部门测试批次完成 → 待确认（内部 待验收确认）
- 版本发布评审通过 → 已发布
开发、构建、冒烟、转测准备在 WBS；测试在部门测试；发布决策在版本规划。
"""
from .routes import blueprint  # noqa: F401

manifest = {
    'id': 'demand_order',
    'name': '需求工单管理',
    'icon': '🧾',
    'group': '业务插件',
    'core': False,
    'version': '17.8.28.6',
    'min_role': 'user',
    'description': '需求工单只做需求定义与确认：全员登记→评审做/不做→方案与验收标准锁定→测试方案确认人编写并锁定测试用例/测试方法→需求闭环确认→已发布/已关闭；用例与部门测试共用一套数据源',
    'endpoint': 'demand_order.overview',
    'url_prefix': '/demand_orders',
    'source': 'builtin',      # v17.8.26.0：平台内置（随安装包发布，不可卸载，可停用）
    'bundled': True,
    'data': {'mode': 'own_db'},
    'tables': [
        'demand_order_orders',
        'demand_order_schemes',
        'demand_order_timeline',
        'demand_order_transfers',
        'demand_order_steps',
        'demand_order_attachments',
    ],
    'openapi': 1,
    'data_open': {
        'ai_readable': True,
        'tables': [
            'demand_order_orders',
            'demand_order_schemes',
            'demand_order_timeline',
            'demand_order_transfers',
            'demand_order_steps',
            'demand_order_attachments',
        ],
        'description': ('demand_order_orders 一行=一条需求工单（no 工单号，title 标题，status 状态，'
                        'priority 优先级，level 方案等级，owner 需求负责人，product_code 产品，'
                        'version_no 目标版本，raised_at 提出日期）；demand_order_schemes 一行=一版实现方案'
                        '（order_id 关联工单，is_current=1 为当前生效版）；demand_order_timeline 一行=一条流转记录；'
                        'demand_order_steps 一行=一次带审批的提交；demand_order_transfers 一行=一次转测交接'),
    },
    'menu': [
        {'name': '需求工单管理', 'endpoint': 'demand_order.overview', 'icon': '🧾'},
    ],
    'workflow': {
        'events': [
            {'key': 'demand_order.registered', 'label': '需求登记',
             'context_fields': ['title', 'priority', 'source', 'product_code'], 'default_policy': 'notify'},
            {'key': 'demand_order.review.passed', 'label': '评审通过，生成工单号',
             'context_fields': ['no', 'title', 'priority', 'review_mode', 'level'], 'default_policy': 'notify'},
            {'key': 'demand_order.scheme.locked', 'label': '方案锁定（含验收标准，指派测试方案确认人）',
             'context_fields': ['no', 'level', 'locked_by', 'test_plan_owner'], 'default_policy': 'notify'},
            {'key': 'demand_order.test_plan.locked', 'label': '测试方案锁定（用例与测试方法）',
             'context_fields': ['no', 'locked_by', 'case_count', 'test_plan_owner'], 'default_policy': 'notify'},
            {'key': 'demand_order.acceptance.passed', 'label': '需求闭环确认（达成/未达成）',
             'context_fields': ['no', 'result', 'version_no', 'accept_by'], 'default_policy': 'notify'},
        ],
    },
}


def _register_workflow_events():
    """v16：把 manifest 里声明的状态变更点注册给审批引擎。

    引擎不存在时静默跳过，插件仍可独立使用；这里只登记需求自己的业务节点。
    """
    try:
        import workflow_engine as wf
    except Exception:
        return
    for ev in manifest.get('workflow', {}).get('events', []):
        try:
            wf.register_event(
                manifest['id'], ev['key'], ev['label'],
                description=ev.get('label', ''),
                icon=manifest.get('icon', '🧾'),
                record_type='demand_order',
                context_fields=[{'key': k, 'label': k} for k in ev.get('context_fields', [])],
                default_policy=ev.get('default_policy', 'notify'),
                plugin_name=manifest.get('name', ''),
            )
        except Exception:
            continue


_register_workflow_events()
