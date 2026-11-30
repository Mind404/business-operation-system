# -*- coding: utf-8 -*-
"""质量测试套壳插件路由。

设计原则：平台这边只有"转换器"，没有业务。
- /quality_testing             套壳首页（继承平台 base.html）：状态 + 内嵌预览 + 打开方式
- /quality_testing/entry       服务端免登：用对接密钥换 JWT，再 302 到质量系统
- /quality_testing/standalone  独立窗口：无平台导航，整页 iframe（新窗口打开用这个）
- /quality_testing/settings    系统地址 / 对接密钥配置（仅平台管理员）
- /quality_testing/health      连通性探测（前端异步拉，避免首屏被外部系统拖慢）
"""
import json
import time
import urllib.error
import urllib.request
from urllib.parse import quote

from flask import jsonify, redirect, render_template, request, session

from plugin_system import get_db
from plugins.base import make_blueprint

from . import settings

blueprint = make_blueprint('quality_testing', __name__)


def _db():
    return get_db()


def _cfg():
    return settings.load(_db())


@blueprint.route('/quality_testing', strict_slashes=False)
def index():
    cfg = _cfg()
    return render_template('quality_testing.html', cfg=cfg,
                           is_admin=(session.get('user_role') == 'platform_admin'),
                           error=request.args.get('error', ''))


@blueprint.route('/quality_testing/standalone', strict_slashes=False)
def standalone():
    """独立窗口用：整页只有质量系统，不带平台导航，关闭即退出。"""
    cfg = _cfg()
    return render_template('quality_testing_standalone.html', cfg=cfg)


@blueprint.route('/quality_testing/entry', strict_slashes=False)
def entry():
    cfg = _cfg()
    if not cfg['sso_key']:
        return redirect(cfg['base_url'])

    payload = json.dumps({
        'username': session.get('username') or '',
        'display_name': session.get('user_name') or '',
        'role': session.get('user_role') or 'user',
    }).encode('utf-8')
    req = urllib.request.Request(
        settings.sso_endpoint(cfg['base_url']), data=payload, method='POST',
        headers={'Content-Type': 'application/json', 'X-Platform-Key': cfg['sso_key']})
    try:
        with urllib.request.urlopen(req, timeout=cfg['timeout']) as resp:
            token = json.loads(resp.read().decode('utf-8')).get('token', '')
    except urllib.error.HTTPError as e:
        detail = e.read().decode('utf-8', 'ignore')[:200]
        return _fail('免登失败（HTTP %s）：%s' % (e.code, detail), cfg)
    except Exception as e:
        return _fail('连不上质量系统：%s' % e, cfg)
    if not token:
        return _fail('免登失败：未取到登录凭据（检查对接密钥是否与质量系统一致）', cfg)
    return redirect('%s/?sso=%s#/overview' % (cfg['base_url'], quote(token)))


@blueprint.route('/quality_testing/health', strict_slashes=False)
def health():
    cfg = _cfg()
    started = time.time()
    try:
        with urllib.request.urlopen(cfg['base_url'] + '/', timeout=min(cfg['timeout'], 4)) as resp:
            code = resp.status
        return jsonify({'ok': 200 <= code < 400, 'status': code,
                        'ms': int((time.time() - started) * 1000), 'url': cfg['base_url']})
    except urllib.error.HTTPError as e:
        return jsonify({'ok': e.code < 500, 'status': e.code,
                        'ms': int((time.time() - started) * 1000), 'url': cfg['base_url'],
                        'msg': '服务可达但返回 %s' % e.code})
    except Exception as e:
        return jsonify({'ok': False, 'status': 0, 'url': cfg['base_url'],
                        'ms': int((time.time() - started) * 1000), 'msg': str(e)})


@blueprint.route('/quality_testing/settings', methods=['GET', 'POST'])
def settings_page():
    if session.get('user_role') != 'platform_admin':
        return render_template('quality_testing.html', cfg=_cfg(), is_admin=False,
                               error='只有平台管理员能改对接配置'), 403
    db = _db()
    if request.method == 'POST':
        base_url = (request.form.get('base_url') or '').strip()
        sso_key = (request.form.get('sso_key') or '').strip()
        timeout = request.form.get('timeout_sec') or 5
        if not base_url.startswith('http://') and not base_url.startswith('https://'):
            return render_template('quality_testing_settings.html', cfg=_cfg(), is_admin=True,
                                   error='系统地址必须以 http:// 或 https:// 开头'), 400
        try:
            timeout = max(2, min(30, int(timeout)))
        except Exception:
            timeout = 5
        settings.save(db, base_url, sso_key, timeout, session.get('username') or '')
        # 保存后立刻探一次，把"地址填错"当场暴露，不用等用户点开页面才发现白屏
        cfg = _cfg()
        started = time.time()
        probe = {'ok': False, 'msg': ''}
        try:
            with urllib.request.urlopen(cfg['base_url'] + '/', timeout=min(cfg['timeout'], 4)) as resp:
                probe = {'ok': 200 <= resp.status < 400, 'msg': 'HTTP %s' % resp.status}
        except Exception as e:
            probe = {'ok': False, 'msg': str(e)}
        return render_template('quality_testing_settings.html', cfg=cfg, is_admin=True,
                               saved='配置已保存，连通性探测：%s（%s，%d ms）'
                                     % ('可达' if probe['ok'] else '不可达', probe['msg'],
                                        int((time.time() - started) * 1000)))
    return render_template('quality_testing_settings.html', cfg=_cfg(), is_admin=True)


def _fail(message, cfg):
    return render_template('quality_testing.html', cfg=cfg,
                           is_admin=(session.get('user_role') == 'platform_admin'),
                           error=message), 502
