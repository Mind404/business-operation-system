# -*- coding: utf-8 -*-
"""部门测试·经典版（quality_testing_classic）。

并行入口：当前原生 quality_testing 保持不变，本插件把旧 Gitee「版本测试系统」
（FastAPI + Vue3）原样内置为一个独立进程，通过平台导航 + SSO 免登进入。

按用户口径只裁掉三类功能：
  - 用户管理 / 独立登录 / 改密（由平台统一账号承接）
  - 系统备份（手动导出、定时备份、备份下载）
  - 系统管理（旧 Admin 用户管理页）
其余任务、迭代、需求、测试点、用例、评审、执行、缺陷、报告、发布说明、
白皮书、反馈、标准模板等业务功能保持旧版实现，不做二次改写。
"""
from .routes import blueprint

manifest = {
    'id': 'quality_testing_classic',
    'name': '部门测试管理·经典版',
    'icon': '🧪',
    'group': '业务插件',
    'core': False,
    'version': '1.0.0',
    'min_role': 'user',
    'description': ('旧 Gitee「版本测试系统」完整业务入口：任务→迭代→转测单→测试范围→'
                    '用例执行→缺陷→报告→发布说明。保留旧版 FastAPI + Vue 页面与全部业务字段，'
                    '仅裁掉用户、系统备份、系统管理，账号走平台 SSO。'),
    'endpoint': 'quality_testing_classic.index',
    'url_prefix': '/quality_testing_classic',
    'source': 'external',
    'tables': [],  # 经典版数据在 app/data/quality_testing_classic.db，附件在 app/uploads/quality_testing_classic，随平台备份
    'menu': [
        {'name': '经典版', 'endpoint': 'quality_testing_classic.index', 'icon': '🧪'},
    ],
    'data_open': {
        'ai_readable': False,
        'tables': [],
        'description': '经典版为旧 FastAPI + Vue 独立库，平台 AI 数据开放不直接读取该库。',
    },
}
