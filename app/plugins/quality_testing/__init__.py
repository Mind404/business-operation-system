# -*- coding: utf-8 -*-
"""部门测试（quality_testing）——平台内轻量测试流程（v17）。

只承接「已转测版本」之后的测试：选版本、拉需求与验收标准、逐条记结论、完成批次。
不做用例/缺陷/外部系统，发布决策在版本规划。
"""
from .routes import blueprint

manifest = {
    'id': 'quality_testing',
    'name': '部门测试',
    'icon': '🧪',
    'group': '业务插件',
    'core': False,
    'version': '17.1.7.0',
    'min_role': 'user',
    'description': '部门测试：选择已转测版本，汇总需求与验收标准，逐条记录通过/不通过/阻塞，完成后写回需求闭环确认',
    'endpoint': 'quality_testing.index',
    'url_prefix': '/quality_testing',
    'source': 'external',
    'tables': ['dt_batches', 'dt_items'],
    'menu': [
        {'name': '测试批次', 'endpoint': 'quality_testing.index', 'icon': '🧪'},
    ],
}
