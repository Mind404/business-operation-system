# -*- coding: utf-8 -*-
"""全站角色与权限判定的唯一入口（v17.11.2.0）

历史上 app.py / demand_order / dept_testing / version_plan 各自写了一个
is_admin()/_is_admin()，有的只认 session['user_role']，有的额外兼容老的
session['role']，于是同一个账号在不同页面权限不一致。

约定：
  * 角色只从会话读，不查库、不建表、不改任何存量数据；
  * 各插件保留自己原来的函数名，只把实现委托到这里，避免再出现第二套判定；
  * 新增权限点先在这里加函数，不要在路由里手写 role 比较。
"""


def _session():
    from flask import session
    return session


def role():
    """当前会话角色：平台登录写 user_role，老登录态可能只有 role。"""
    s = _session()
    return (s.get('user_role') or s.get('role') or '').strip()


def user_name():
    s = _session()
    return (s.get('user_name') or s.get('username') or '').strip()


def is_platform_admin():
    """平台管理员：用户管理、插件管理、备份、日志等系统级动作。"""
    return role() == 'platform_admin'


def is_admin():
    """管理员组：平台管理员 + 业务管理员。"""
    return role() in ('admin', 'platform_admin')


def is_guest():
    return role() == 'guest'


def require_admin():
    """业务管理动作的统一校验；不满足时由调用方决定如何提示。"""
    return is_admin()


def is_admin_identity(value, users=None):
    """按“人名/id”反查是否管理员（用于存量字段里存的是名字而不是 id 的场景）。"""
    raw = (value or '').strip()
    if not raw:
        return False
    if users is not None:
        for u in users:
            if raw in ((u.get('username') or ''), (u.get('display_name') or '')):
                return (u.get('role') or '') in ('platform_admin', 'admin')
    return raw.lower() in ('admin', '系统管理员')
