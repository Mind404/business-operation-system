# -*- coding: utf-8 -*-
"""
系统配置文件
管理员可在此修改端口号、调试模式等配置，无需改动 app.py 源码。
配置优先级：命令行参数 > 环境变量 > 本文件 > 默认值
"""

APP_VERSION = "17.9.22.2"  # v17.9.22.2：回收站统一入口、恢复编号校验与授权恢复
LOCK_UNLOCK_HOURS = 72  # 锁定解除审批通过后的修改窗口（小时）

# waitress 生产服务器并发参数（v17.9.21.0 起：32 线程 / 512 连接）
# 说明：30 个浏览器同时打开页面时，每个页面还会并发拉 CSS/JS/图片，128 个连接槽不够，
# 请求会排队到 20 秒 channel_timeout 才处理，用户侧表现为“页面/按钮长时间没反应”。
# 32 线程 + 512 连接实测 30 并发读 P95 894ms；空闲连接由 20 秒 channel_timeout 及时回收。
WAITRESS_THREADS = 32
WAITRESS_CONNECTION_LIMIT = 512


# 服务端口号（默认5000，管理员可按需修改）
# 注意：避免使用 6000（Chrome/Edge 浏览器会拦截）、8080（常被其他服务占用）
PORT = 5000

# 调试模式（开发时设为True，生产环境务必设为False）
# 便携版默认关闭：使用 waitress 生产服务器，更稳定且不需要额外依赖
DEBUG = False

# 数据库文件路径（默认与 app.py 同目录）
# DATABASE = 'business.db'
