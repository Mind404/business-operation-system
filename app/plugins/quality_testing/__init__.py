# -*- coding: utf-8 -*-
"""质量测试系统插件（平台内置功能：用例 / 缺陷 / 执行记录）。"""

from .routes import blueprint

manifest = {
    'id': 'quality_testing',
    'name': '质量测试系统',
    'icon': '🧪',
    'group': '业务',
    'core': False,
    'description': '用例设计、用例执行、缺陷跟踪与执行批次管理（平台内功能，安装即用，AI 可读）',
    'endpoint': 'quality_testing.index',
    'url_prefix': '/quality_testing',
    # 三张业务表走平台统一建表入口，插件管理页可见，备份一并覆盖
    'tables': ['qt_case_items', 'qt_bug_items', 'qt_run_items'],
    'min_role': 'user',
    # v12.10.0：插件 UI 自治模式。embed=平台只做宿主，插件在自己的 iframe 里运行，
    # 插件自带的页签/分页/脚本不再被平台 shell 压扁；shell=沿用旧的"只交 content"模式。
    'ui_mode': 'embed',
    'menu': [
        {'name': '质量测试', 'endpoint': 'quality_testing.index', 'icon': '🧪'},
    ],
}
