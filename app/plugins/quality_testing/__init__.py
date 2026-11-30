# -*- coding: utf-8 -*-
"""质量测试（quality_testing）——外链套壳插件。

v16 架构决定：质量测试能力不再做进平台内部，而是独立部署一套质量系统（云端
不同端口），平台侧只保留这一层"套壳转换器"：

- 导航入口 + 内嵌预览 + 独立窗口打开
- 平台账号免登（服务端用对接密钥换 JWT，密钥绝不下发浏览器）
- 系统地址与密钥可在平台里配置，不再写死在源码
- 健康探测，地址不通时给出人话提示而不是白屏

业务数据（批次/用例/缺陷/报告）全部在质量系统自己的库里，平台插件库只存配置。
"""
from .routes import blueprint

manifest = {
    'id': 'quality_testing',
    'name': '质量测试',
    'icon': '🧪',
    'group': '业务插件',
    'core': False,
    'version': '16.0.1.0',
    'min_role': 'user',
    'description': '外链版本测试系统的套壳插件：入口、免登、配置与状态，业务不在平台内',
    'endpoint': 'quality_testing.index',
    'url_prefix': '/quality_testing',
    # source=external：平台按目录型外部插件登记，配置存自己的 data/quality_testing.db
    'source': 'external',
    'tables': ['qt_settings'],
    'menu': [
        {'name': '质量总览', 'endpoint': 'quality_testing.index', 'icon': '🏠'},
        {'name': '系统设置', 'endpoint': 'quality_testing.settings_page', 'icon': '⚙️'},
    ],
}
