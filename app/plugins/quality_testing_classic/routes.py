# -*- coding: utf-8 -*-
"""部门测试·经典版：平台导航入口 + 旧 FastAPI/Vue 独立进程 + 平台 SSO。

保留旧项目全部业务页面与接口，只裁掉用户、系统备份、系统管理。
"""
import json
import urllib.error
import urllib.request
from urllib.parse import quote

from flask import jsonify, redirect, render_template, request, session

from plugins.base import make_blueprint

from . import launcher, settings
from .sync_data import pull_from_current, push_to_current

blueprint = make_blueprint('quality_testing_classic', __name__)


def _sso(username: str, display_name: str, role: str, port: int) -> str:
    payload = json.dumps({
        'username': username,
        'display_name': display_name,
        'role': role,
    }).encode('utf-8')
    req = urllib.request.Request(
        f'http://{settings.HOST}:{port}/api/auth/platform-sso',
        data=payload, method='POST',
        headers={'Content-Type': 'application/json',
                 'X-Platform-Key': settings.SSO_KEY})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode('utf-8')).get('token', '')


@blueprint.route('/quality_testing_classic')
def index():
    error = ''
    port = launcher.current_port()
    try:
        port = launcher.ensure_started()
    except Exception as e:  # 端口占用、依赖缺失、启动超时
        error = str(e)
    return render_template('quality_testing_classic_index.html',
                           error=error, port=port)


@blueprint.route('/quality_testing_classic/entry')
def entry():
    try:
        port = launcher.ensure_started()
        token = _sso(session.get('username') or '',
                     session.get('user_name') or '',
                     session.get('user_role') or 'user', port)
    except urllib.error.HTTPError as e:
        detail = e.read().decode('utf-8', 'ignore')[:200]
        return render_template('quality_testing_classic_index.html',
                               error=f'平台免登失败（HTTP {e.code}）：{detail}',
                               port=launcher.current_port())
    except Exception as e:
        return render_template('quality_testing_classic_index.html',
                               error=f'经典版启动或免登失败：{e}',
                               port=launcher.current_port())
    if not token:
        return render_template('quality_testing_classic_index.html',
                               error='平台免登失败：未获取到登录凭据',
                               port=port)
    return redirect(f'http://{settings.HOST}:{port}/?sso={quote(token)}#/overview')


def _admin_only():
    if session.get('user_role') != 'platform_admin':
        return jsonify({'ok': False, 'msg': '仅平台管理员可执行数据同步'}), 403
    return None


@blueprint.route('/quality_testing_classic/sync/pull', methods=['POST'])
def sync_pull():
    denied = _admin_only()
    if denied:
        return denied
    try:
        stats = pull_from_current()
        return jsonify({'ok': True, 'msg': '已从当前部门测试导入经典版', 'stats': stats})
    except Exception as e:
        return jsonify({'ok': False, 'msg': f'导入失败：{e}'}), 500


@blueprint.route('/quality_testing_classic/sync/push', methods=['POST'])
def sync_push():
    denied = _admin_only()
    if denied:
        return denied
    try:
        stats = push_to_current()
        return jsonify({'ok': True, 'msg': '已把经典版数据同步回当前部门测试', 'stats': stats})
    except Exception as e:
        return jsonify({'ok': False, 'msg': f'同步失败：{e}'}), 500
