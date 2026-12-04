# -*- coding: utf-8 -*-
"""版本规划管理（version_plan）· v17.5.0.0

只负责「版本」这一层：产品 → 版本 → 需求排期（需求来自需求工单库）→ 发布说明 → 客户矩阵。
需求登记、评审「做 / 不做」、优先级、方案、WBS、转测、验收、入库全部在「需求工单」插件。

v16.0.7.0 移除的旧模块：需求过滤/评分、需求评估、车次日历、装车工作台、客户回告。
v17.5 恢复旧版发布受控：7 项确认清单 + 产品/测试/发布经理三方签核（客户定制加客户代表）。
旧表不再写入插件表清单：页面「历史归档」在旧库存在时只读查看。
"""
from .routes import blueprint

LEGACY_TABLES = [
    'version_plan_demands',
    'version_plan_trains',
    'version_plan_items',
    'version_plan_load_changes',
    'version_plan_assessments',
    'version_plan_checks',
    'version_plan_signoffs',
    'version_plan_notices',
    'version_plan_customer_products',
]

manifest = {
    'id': 'version_plan',
    'name': '版本规划管理',
    'icon': '🗺️',
    'group': '业务插件',
    'core': False,
    'version': '17.5.0.0',
    'min_role': 'user',
    'description': '版本层：版本范围、冻结、开发/测试状态、发布评审与发布；需求方案已定后进入版本候选，测试完成且需求闭环确认后指定评审人评审发布',
    'endpoint': 'version_plan.index',
    'url_prefix': '/version_plan',
    'source': 'external',
    'tables': ['version_plan_products', 'version_plan_versions', 'version_plan_customers',
               'version_plan_releases', 'version_plan_release_checks', 'version_plan_release_signoffs',
               'version_plan_logs', 'version_plan_pool'],
    'menu': [
        {'name': '工作台', 'endpoint': 'version_plan.index', 'icon': '🏠'},
        {'name': '需求池', 'endpoint': 'version_plan.pool', 'icon': '📋'},
        {'name': '版本与排期', 'endpoint': 'version_plan.versions', 'icon': '🗓️'},
        {'name': '产品', 'endpoint': 'version_plan.products', 'icon': '📦'},
        {'name': '客户', 'endpoint': 'version_plan.customers', 'icon': '🏢'},
        {'name': '报表', 'endpoint': 'version_plan.report', 'icon': '📊'},
        {'name': '历史归档', 'endpoint': 'version_plan.archive', 'icon': '🗄️'},
    ],
    'openapi': 1,
    'data_open': {
        'ai_readable': True,
        'tables': [
            'version_plan_products',
            'version_plan_versions',
            'version_plan_customers',
            'version_plan_releases',
            'version_plan_pool',
        ],
        'description': ('version_plan_products 一行=一个产品（code 产品编号，name 产品名，status 启用/停用）；'
                        'version_plan_versions 一行=一个版本（version_no 版本号，product_code 所属产品，'
                        'vtype 迭代/热修复/客户定制，status 规划中/已冻结/开发中/测试中/已发布/已归档）；'
                        'version_plan_customers 一行=一个客户（当前在用/在整合/定制分支版本、合回目标与期限）；'
                        'version_plan_releases 一行=一份发布说明（version_no+product_code 双键，content 发布内容，'
                        'rollback_plan 回滚方案）；version_plan_pool 一行=一条需求在版本规划层的处理记录'
                        '（order_id 工单id，state 待过滤/规划池/已排期/挂起/不做，note 原因，prior_status 原状态）；'
                        '需求清单不落本插件表，实时读取 demand_order 的 version_no 归属'),
    },
}
