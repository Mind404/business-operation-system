# -*- coding: utf-8 -*-
"""共享信息列表插件（基于 Univer 开源项目官方 SDK）"""
from .routes import blueprint

manifest = {
'source': 'builtin',  # 平台自带
        'id': 'univer_sheet', 'bundled': True,  # 平台自带，不属于外部插件
    'name': '共享信息列表',
    'icon': '📋',
    'group': '业务插件',
    'core': False,
    'data': {'mode': 'main_db_prefix'},
    'version': '17.8.30.1',
    'description': '共享信息列表：用 Univer 表格承载跨部门共享信息、清单和轻量台账（公式/样式/合并单元格/筛选/多工作表），快照落库、版本轮询同步、乐观锁防覆盖',
    'endpoint': 'univer_sheet.index',
    'url_prefix': '/univer',
    'tables': ['univer_rooms', 'univer_room_acl'],
    'menu': [
        {'name': '共享信息列表', 'endpoint': 'univer_sheet.index', 'icon': '📋'},
    ],
}
