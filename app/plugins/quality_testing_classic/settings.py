# -*- coding: utf-8 -*-
"""经典版插件配置：独立 FastAPI 进程 + 平台 SSO。"""

# 平台与服务端共享的固定对接密钥；旧系统 security.py 内置同一默认值
SSO_KEY = "qt-platform-sso-2026"

# 优先端口；被占用时自动向后探测
BASE_PORT = 8010
PORT_RANGE = 12

# 经典版前端在 iframe 内运行，后端只监听本机回环
HOST = "127.0.0.1"
