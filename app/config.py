# -*- coding: utf-8 -*-
"""
系统配置文件
管理员可在此修改端口号、调试模式等配置，无需改动 app.py 源码。
配置优先级：命令行参数 > 环境变量 > 本文件 > 默认值
"""

APP_VERSION = "17.9.54.5"  # v17.9.54.5：修关闭需求弹窗（输入法 Esc 误关、取消后卡「提交中」）+ 部门测试旧角色归一 + 列表筛选改局部刷新

# 备份保留策略（v17.9.24.0）
# 数据库/插件包：每类保留 7 份；附件全量包默认只保留最近 2 份，避免附件把磁盘吃满。
# 手动“完整备份”生成的附件包单独保留 7 份，仍可用于迁移/升级前留档。
BACKUP_DB_KEEP = 7
BACKUP_FILES_KEEP = 2
BACKUP_MANUAL_FILES_KEEP = 7
# 后台 heavy 完整备份（插件包+附件）间隔：168 小时=7 天；手动完整备份不受此限制。
HEAVY_BACKUP_INTERVAL_HOURS = 168

# 存储告警阈值（v17.9.24.0）
STORAGE_C_FREE_MIN_GB = 20
STORAGE_DATA_USED_MAX_PCT = 80
LOCK_UNLOCK_HOURS = 72  # 锁定解除审批通过后的修改窗口（小时）

# waitress 生产服务器并发参数（v17.9.21.0 起：32 线程 / 512 连接）
# 说明：30 个浏览器同时打开页面时，每个页面还会并发拉 CSS/JS/图片，128 个连接槽不够，
# 请求会排队到 20 秒 channel_timeout 才处理，用户侧表现为“页面/按钮长时间没反应”。
# 32 线程 + 512 连接实测 30 并发读 P95 894ms；空闲连接由 20 秒 channel_timeout 及时回收。
WAITRESS_THREADS = 16  # v17.9.49.0：每进程线程 32→16（实测吞吐更高、尾延迟更低）
WAITRESS_CONNECTION_LIMIT = 512


# 服务端口号（默认5000，管理员可按需修改）
# 注意：避免使用 6000（Chrome/Edge 浏览器会拦截）、8080（常被其他服务占用）
PORT = 5000

# 调试模式（开发时设为True，生产环境务必设为False）
# 便携版默认关闭：使用 waitress 生产服务器，更稳定且不需要额外依赖
DEBUG = False

# 数据库文件路径（默认与 app.py 同目录）
# DATABASE = 'business.db'
