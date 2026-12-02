# -*- coding: utf-8 -*-
"""需求工单（demand_order）· v16 原生插件

流程基线：《模组开发流程及质量控制》需求泳道
    需求登记 → 评审分流（普通·调度会 / 紧急·项目组临时组会）→ 评审通过自动生成工单号
    → 方案锁定 L1/L2/L3 → 任务分解（跳 WBS 并回填项目号）→ 开发 → 自测 → 代码上库审查
    → 构建 → 冒烟 → 发起转测（后续接外部质量系统）

与 v15 的差异（架构级）：
1. 质量测试不再内嵌，本插件只负责「开发及转测前的状态」，转测之后交给外部系统；
2. 状态变更点向审批引擎注册（register_event），平台可以在审批中心给这些节点配审批规则；
3. 详情页按 5 个流程阶段分页（概览/方案与分解/开发/构建与转测/验收交付）+ 只读流程档案，字段按角色与状态可编辑，不再只读；
4. 开发链 7 个推进动作先提交审批、选择审批人，通过后自动推进，每一步填写与审批意见留档可回看。
"""
from .routes import blueprint  # noqa: F401

manifest = {
    'id': 'demand_order',
    'name': '需求工单',
    'icon': '🧾',
    'group': '业务插件',
    'core': False,
    'version': '16.4.0.0',
    'min_role': 'user',
    'description': '模组开发流程主干（关闭来源分三类：评审驳回/版本规划不做/人工关闭）：全员登记→评审结论（做/不做）→优先级最终确认→方案+测试计划锁定→任务分解并落 WBS→开发自测→上库审查→构建冒烟→转测→需求方验收确认→入库→出库（入库/出库均接审批门禁）',
    'endpoint': 'demand_order.index',
    'url_prefix': '/demand_orders',
    'source': 'external',
    'tables': [
        'demand_order_orders',
        'demand_order_schemes',
        'demand_order_timeline',
        'demand_order_transfers',
        'demand_order_steps',
    ],
    'menu': [
        {'name': '需求工单', 'endpoint': 'demand_order.index', 'icon': '🧾'},
    ],
    'workflow': {
        'events': [
            {'key': 'demand_order.registered', 'label': '需求登记',
             'context_fields': ['title', 'priority', 'source', 'product_code'], 'default_policy': 'notify'},
            {'key': 'demand_order.review.passed', 'label': '评审通过，生成工单号',
             'context_fields': ['no', 'title', 'priority', 'review_mode', 'level'], 'default_policy': 'notify'},
            {'key': 'demand_order.priority.confirmed', 'label': '优先级最终确认',
             'context_fields': ['no', 'priority', 'level', 'confirmed_by'], 'default_policy': 'notify'},
            {'key': 'demand_order.scheme.locked', 'label': '方案锁定（含测试计划）',
             'context_fields': ['no', 'level', 'locked_by'], 'default_policy': 'notify'},
            {'key': 'demand_order.task.decomposed', 'label': '任务分解已落 WBS',
             'context_fields': ['no', 'wbs_project_id', 'task_count'], 'default_policy': 'notify'},
            {'key': 'demand_order.dev.ready_test', 'label': '开发自测完成，发起转测',
             'context_fields': ['no', 'version_no', 'build_no', 'dev_owner'], 'default_policy': 'notify'},
            {'key': 'demand_order.test.submitted', 'label': '已发起转测（外部质量系统建单）',
             'context_fields': ['no', 'version_no', 'campaign_id', 'round_id'], 'default_policy': 'notify'},
            {'key': 'demand_order.test.passed', 'label': '转测通过，可进入入库',
             'context_fields': ['no', 'version_no', 'campaign_id'], 'default_policy': 'notify'},
            {'key': 'demand_order.acceptance.passed', 'label': '需求方验收确认（达成/未达成）',
             'context_fields': ['no', 'result', 'version_no', 'accept_by'], 'default_policy': 'notify'},
            {'key': 'demand_order.stock.in', 'label': '版本入库',
             'context_fields': ['no', 'version_no', 'build_no', 'stock_location', 'stock_receiver'], 'default_policy': 'notify'},
            {'key': 'demand_order.stock.out', 'label': '版本出库',
             'context_fields': ['no', 'version_no', 'build_no', 'out_receiver', 'out_destination'], 'default_policy': 'notify'},
        ],
    },
}


def _register_workflow_events():
    """v16：把 manifest 里声明的状态变更点注册给审批引擎。

    v13 基线没有「按清单自动注册」的机制，插件必须自己在导入时登记；
    引擎未移植（workflow_engine 不存在）时静默跳过，插件仍可独立使用。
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
