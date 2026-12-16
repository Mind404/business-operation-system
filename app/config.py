# -*- coding: utf-8 -*-
"""
系统配置文件
管理员可在此修改端口号、调试模式等配置，无需改动 app.py 源码。
配置优先级：命令行参数 > 环境变量 > 本文件 > 默认值
"""

APP_VERSION = "17.9.18.6"  # v17.9.18.6：补齐发布资料包证据链、附件备份覆盖 data/*_uploads、发布节点提醒
LOCK_UNLOCK_HOURS = 72  # 锁定解除审批通过后的修改窗口（小时）

# waitress 生产服务器并发参数（v17.9.8.0：64 人内网实测后收敛为 16 线程 / 128 连接）
# 说明：页面渲染是 CPU 密集型，线程开太多会互相抢 GIL；16 线程足够 60 人日常使用。
# 连接上限不要超过 160：waitress 空闲连接默认保留 120 秒，会占满 select 句柄。
WAITRESS_THREADS = 16
WAITRESS_CONNECTION_LIMIT = 128


# 服务端口号（默认5000，管理员可按需修改）
# 注意：避免使用 6000（Chrome/Edge 浏览器会拦截）、8080（常被其他服务占用）
PORT = 5000

# 调试模式（开发时设为True，生产环境务必设为False）
# 便携版默认关闭：使用 waitress 生产服务器，更稳定且不需要额外依赖
DEBUG = False

# 数据库文件路径（默认与 app.py 同目录）
# DATABASE = 'business.db'
