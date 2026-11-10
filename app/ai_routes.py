# -*- coding: utf-8 -*-
"""
平台管理员 AI 智能助手（v12.4.1）
====================================
- 仅平台管理员（platform_admin）可访问：页面、接口全部拦截，其他角色不可感知
- 支持接入本地 / 云端 OpenAI 兼容大模型（Ollama、OpenAI、各类中转服务）
- AI 可读取系统全部数据库（含插件数据表），用于问答与数据分析
- 全部使用标准库实现（urllib），便携版零新增依赖
"""
import json
import re
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime

from flask import Blueprint, Response, current_app, g, jsonify, render_template, request, session

ai_bp = Blueprint('ai_admin', __name__, url_prefix='/admin/ai')


def _db():
    if 'ai_db' not in g:
        g.ai_db = sqlite3.connect(current_app.config['DATABASE'])
        g.ai_db.row_factory = sqlite3.Row
        _init_tables(g.ai_db)
    return g.ai_db


def _init_tables(db):
    """会话与消息表（幂等建表）"""
    db.execute('''CREATE TABLE IF NOT EXISTS ai_conversations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT DEFAULT '新会话',
        created_at TEXT,
        updated_at TEXT,
        msg_count INTEGER DEFAULT 0,
        char_count INTEGER DEFAULT 0,
        summary TEXT DEFAULT '',
        summary_up_to_id INTEGER DEFAULT 0
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS ai_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conv_id INTEGER NOT NULL,
        role TEXT,
        content TEXT,
        created_at TEXT,
        aborted INTEGER DEFAULT 0
    )''')
    # 幂等迁移：中止标记列（旧库补列）
    cols = [r[1] for r in db.execute('PRAGMA table_info(ai_messages)').fetchall()]
    if 'aborted' not in cols:
        db.execute('ALTER TABLE ai_messages ADD COLUMN aborted INTEGER DEFAULT 0')
    # v12.5.20：分层记忆列（长期摘要 + 压缩覆盖点）
    ccols = [r[1] for r in db.execute('PRAGMA table_info(ai_conversations)').fetchall()]
    if 'summary' not in ccols:
        db.execute('ALTER TABLE ai_conversations ADD COLUMN summary TEXT DEFAULT \'\'')
    if 'summary_up_to_id' not in ccols:
        db.execute('ALTER TABLE ai_conversations ADD COLUMN summary_up_to_id INTEGER DEFAULT 0')
    # v12.10.3：AI 运行设置（引擎开关 / SQL 步骤超时），供 UI 切换，不用改环境变量
    db.execute('''CREATE TABLE IF NOT EXISTS ai_settings (
        k TEXT PRIMARY KEY,
        v TEXT
    )''')
    db.commit()


def _require_platform():
    """非平台管理员：页面/接口一律拒绝（返回 False 表示无权限）"""
    return session.get('user_role') == 'platform_admin'


def _deny():
    return jsonify({'ok': False, 'msg': '仅平台管理员可访问'}), 403


# ============================================================
# 页面
# ============================================================
@ai_bp.route('/')
def index():
    if not _require_platform():
        return render_template('error.html', title='无权限访问', message='仅平台管理员可访问此功能'), 403
    return render_template('admin_ai.html')


# ============================================================
# 运行设置（v12.10.3：分析引擎 / SQL 超时 / 中断自动续写，均可在页面切换）
# ============================================================
@ai_bp.route('/api/settings', methods=['GET'])
def get_settings():
    if not _require_platform():
        return _deny()
    return jsonify({'ok': True, 'settings': {
        'engine': _ai_engine(),
        'sql_timeout': _setting('sql_timeout', '90'),
        'auto_continue': _setting('ai_auto_continue', '1'),
        'n_ctx': _setting('n_ctx', ''),
        'env_engine': (__import__('os').environ.get('AI_ENGINE') or ''),
    }})


@ai_bp.route('/api/settings', methods=['POST'])
def save_settings():
    if not _require_platform():
        return _deny()
    d = request.get_json(silent=True) or {}
    db = _db()
    allow = {'ai_engine', 'sql_timeout', 'ai_auto_continue', 'n_ctx'}
    for k, v in (d or {}).items():
        if k not in allow:
            continue
        if k == 'ai_engine' and str(v).lower() not in ('sql', 'rows'):
            continue
        db.execute('INSERT INTO ai_settings (k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v',
                   (k, str(v)))
    db.commit()
    return jsonify({'ok': True, 'engine': _ai_engine()})


# ============================================================
# 服务商配置 CRUD
# ============================================================
@ai_bp.route('/api/providers')
def list_providers():
    if not _require_platform():
        return _deny()
    rows = _db().execute('SELECT * FROM ai_providers ORDER BY id').fetchall()
    return jsonify({'ok': True, 'providers': [dict(r) for r in rows]})


@ai_bp.route('/api/providers/save', methods=['POST'])
def save_provider():
    if not _require_platform():
        return _deny()
    d = request.get_json(silent=True) or {}
    pid = d.get('id')
    name = (d.get('name') or '').strip()
    api_url = (d.get('api_url') or '').strip()
    api_key = (d.get('api_key') or '').strip()
    models = (d.get('models') or '').strip()
    default_model = (d.get('default_model') or '').strip()
    enabled = 1 if d.get('enabled') else 0
    # v12.9.0：上下文窗口（tokens），0/空 = 使用 32k 兜底；单轮数据预算按它的 50% 计算
    try:
        n_ctx = max(0, int(d.get('n_ctx') or 0))
    except Exception:
        n_ctx = 0
    if not name:
        return jsonify({'ok': False, 'msg': '请填写服务商名称'})
    if not api_url:
        return jsonify({'ok': False, 'msg': '请填写 API 地址'})
    db = _db()
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if pid:
        db.execute('UPDATE ai_providers SET name=?, api_url=?, api_key=?, models=?, default_model=?, enabled=?, n_ctx=?, updated_at=? WHERE id=?',
                   (name, api_url, api_key, models, default_model, enabled, n_ctx, now, pid))
    else:
        cur = db.execute('INSERT INTO ai_providers (name, api_url, api_key, models, default_model, enabled, n_ctx, updated_at) VALUES (?,?,?,?,?,?,?,?)',
                         (name, api_url, api_key, models, default_model, enabled, n_ctx, now))
        pid = cur.lastrowid
    db.commit()
    return jsonify({'ok': True, 'id': pid})


@ai_bp.route('/api/providers/<int:pid>/delete', methods=['POST'])
def delete_provider(pid):
    if not _require_platform():
        return _deny()
    db = _db()
    db.execute('DELETE FROM ai_providers WHERE id=?', (pid,))
    db.commit()
    return jsonify({'ok': True})


# ============================================================
# 连通性检测：拉取模型列表
# ============================================================
@ai_bp.route('/api/detect', methods=['POST'])
def detect():
    if not _require_platform():
        return _deny()
    d = request.get_json(silent=True) or {}
    api_url = (d.get('api_url') or '').strip().rstrip('/')
    api_key = (d.get('api_key') or '').strip()
    if not api_url:
        return jsonify({'ok': False, 'msg': '请先填写 API 地址'})
    url = api_url + '/models'
    req = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + api_key} if api_key else {})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
        try:
            data = json.loads(raw)
        except Exception:
            return jsonify({'ok': True, 'msg': '服务可达，但返回内容不是标准 JSON，请确认地址为 OpenAI 兼容 /v1 端点', 'models': []})
        models = []
        # OpenAI 兼容: data[].id ；Ollama 也兼容此格式
        for m in (data.get('data') or []):
            mid = m.get('id') or m.get('name')
            if mid:
                models.append(mid)
        if not models and isinstance(data, dict) and data.get('models'):
            for m in data['models']:
                mid = m.get('name') or m.get('id')
                if mid:
                    models.append(mid)
        if not models:
            return jsonify({'ok': True, 'msg': '服务可达，但未能解析出模型列表（页面中手工填写模型名即可）', 'models': []})
        return jsonify({'ok': True, 'msg': '连接成功，发现 %d 个模型' % len(models), 'models': models})
    except urllib.error.HTTPError as e:
        return jsonify({'ok': False, 'msg': _explain_error(
            'HTTP %d %s' % (e.code, e.read().decode('utf-8', errors='replace')[:300]), api_url)})
    except Exception as e:
        return jsonify({'ok': False, 'msg': _explain_error(str(e), api_url)})


@ai_bp.route('/api/test_connection', methods=['POST'])
def test_connection():
    """v12.10.4：真实发一次最小对话请求，验证「地址 + 密钥 + 模型名」三样都对。

    只测 /models 不能证明能生成回答（模型名写错、显存不足、服务只是半启动都会漏）。
    """
    if not _require_platform():
        return _deny()
    d = request.get_json(silent=True) or {}
    pid = d.get('provider_id')
    api_url = (d.get('api_url') or '').strip().rstrip('/')
    api_key = (d.get('api_key') or '').strip()
    model = (d.get('model') or '').strip()
    if pid:
        try:
            row = _db().execute('SELECT * FROM ai_providers WHERE id=?', (pid,)).fetchone()
        except Exception:
            row = None
        if not row:
            return jsonify({'ok': False, 'msg': '服务商不存在'})
        api_url = (row['api_url'] or '').rstrip('/')
        api_key = row['api_key'] or ''
        model = model or (row['default_model'] or '')
        if not model:
            models = [m.strip() for m in (row['models'] or '').split(',') if m.strip()]
            model = models[0] if models else ''
    if not api_url:
        return jsonify({'ok': False, 'msg': '请先填写 API 地址'})
    if not model:
        return jsonify({'ok': False, 'msg': '请先填写模型名（可先点“检测”拉取列表）'})
    import time as _time
    t0 = _time.time()
    try:
        text = _chat_request(api_url, api_key, model,
                             [{'role': 'user', 'content': '只回复两个字：正常'}],
                             timeout=30, max_tokens=16)
    except Exception as e:
        return jsonify({'ok': False, 'msg': _explain_error(str(e), api_url)})
    cost = int((_time.time() - t0) * 1000)
    if text.startswith('【调用失败】'):
        return jsonify({'ok': False, 'msg': text.replace('【调用失败】', ''), 'elapsed_ms': cost})
    if text.startswith('【返回格式异常】'):
        return jsonify({'ok': False, 'msg': '服务能连通，但返回格式不是 OpenAI 兼容格式：' + text[:200],
                        'elapsed_ms': cost})
    return jsonify({'ok': True, 'elapsed_ms': cost,
                    'msg': '连接成功：模型 %s 已响应（%d ms）' % (model, cost),
                    'sample': (text or '')[:120]})


# ============================================================
# 会话管理（持久化）：新建 / 列表 / 消息 / 删除
# ============================================================
def _now_str():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


@ai_bp.route('/api/conversations')
def list_conversations():
    if not _require_platform():
        return _deny()
    rows = _db().execute(
        'SELECT id, title, created_at, updated_at, msg_count, char_count '
        'FROM ai_conversations ORDER BY updated_at DESC LIMIT 100').fetchall()
    return jsonify({'ok': True, 'conversations': [dict(r) for r in rows]})


@ai_bp.route('/api/conversations', methods=['POST'])
def new_conversation():
    if not _require_platform():
        return _deny()
    db = _db()
    now = _now_str()
    cur = db.execute('INSERT INTO ai_conversations (title, created_at, updated_at) VALUES (?,?,?)',
                     ('新会话', now, now))
    db.commit()
    return jsonify({'ok': True, 'id': cur.lastrowid})


@ai_bp.route('/api/conversations/<int:cid>/messages')
def conv_messages(cid):
    if not _require_platform():
        return _deny()
    db = _db()
    conv = db.execute('SELECT * FROM ai_conversations WHERE id=?', (cid,)).fetchone()
    if not conv:
        return jsonify({'ok': False, 'msg': '会话不存在'}), 404
    rows = db.execute('SELECT id, role, content, created_at, aborted FROM ai_messages WHERE conv_id=? ORDER BY id', (cid,)).fetchall()
    return jsonify({'ok': True, 'conversation': dict(conv), 'messages': [dict(r) for r in rows]})


@ai_bp.route('/api/conversations/<int:cid>/delete', methods=['POST'])
def delete_conversation(cid):
    if not _require_platform():
        return _deny()
    db = _db()
    db.execute('DELETE FROM ai_messages WHERE conv_id=?', (cid,))
    db.execute('DELETE FROM ai_conversations WHERE id=?', (cid,))
    db.commit()
    return jsonify({'ok': True})


# ============================================================
# 数据库上下文采集（含插件表）：只读、白名单表名、按问题相关性、仅注入有数据表
# ============================================================
_SAFE_TABLE = re.compile(r'^[A-Za-z0-9_]+$')
# v12.7.10.8：AI 上下文只允许业务表。平台系统表（会话令牌/日志/插件登记）一律不注入，
# 否则登录 token、操作审计、插件安装清单会随用户问题外发给 LLM provider。
# v12.10.4：改为「只排除真正的凭据/内部表」。用户要求 AI 能读到完整数据、全字段可见，
# 所以账号表(users)、审计(operation_logs)、插件登记(plugin_registry/plugin_tables)、
# 审批(approval_requests) 都放开了；字段级的密码/密钥仍由 _SENSITIVE_COL 屏蔽。
_EXCLUDE_TABLES = (
    'schema_version', 'ai_chat_logs', 'ai_providers', 'ai_conversations', 'ai_messages',
    # 会话表存登录令牌（token 字符串），外发等于泄密，必须排除
    'user_sessions', 'plugin_db_archive',
    # 分块续读游标（内部状态，不是业务数据）
    'ai_analysis_cursor')

_TABLE_OWNER_CACHE = {}


def _table_owner(table):
    """v12.9.0 来源标识：这张业务表属于哪个插件（未登记 → 平台）。
    多个插件可能有同名表，注入前统一标来源，AI 才不会把两家的数据混在一起说。"""
    if table in _TABLE_OWNER_CACHE:
        return _TABLE_OWNER_CACHE[table]
    owner = '平台'
    try:
        row = get_db().execute('SELECT plugin_id FROM plugin_tables WHERE actual_name=?',
                               (table,)).fetchone()
        if row and row[0]:
            owner = '插件 %s' % row[0]
    except Exception:
        pass
    _TABLE_OWNER_CACHE[table] = owner
    return owner


def _table_words(question):
    """从问题中提取关键词（中英文单词/短语片段），返回按长度优先去重排序的列表，
    用于表相关性匹配与行数据搜索（实体词越长越具区分度，排前面）。"""
    words = set()
    # 英文单词/数字（含型号类：SAM203 / 5G / WiFi6）
    for w in re.findall(r'[a-zA-Z][a-zA-Z0-9_-]{1,}', question.lower()):
        words.add(w)
    # 中文 2-6 字滑动片段（去常见虚词/业务泛词）
    cn = re.findall(r'[\u4e00-\u9fa5]{2,6}', question)
    stop = {'什么', '多少', '如何', '怎么', '为什么', '是否', '统计', '分析', '汇总', '查看', '查询',
            '目前', '当前', '情况', '状态', '数量', '进度', '完成', '计划', '项目', '任务', '数据',
            '有没有', '需要', '一下', '可以', '帮我', '以及', '还有', '全部', '各个',
            '多少', '哪些', '几个', '一', '两', '三', '四', '五', '六', '七', '八', '九', '十'}
    for w in cn:
        for i in range(len(w)):
            for j in range(i + 2, min(i + 5, len(w) + 1)):
                frag = w[i:j]
                if frag not in stop:
                    words.add(frag)
    # 长度优先（实体名长片段优先），等长按字典序，最多取 12 个
    ordered = sorted(words, key=lambda x: (-len(x), x))
    return ordered[:12]


# v12.10.4：只屏蔽认证凭据类列；手机号/邮箱/身份证等业务字段全部可见（与 ai_analysis 口径一致）
_SENSITIVE_COL = ('password', 'passwd', 'pwd', 'password_hash', 'passwd_hash', 'hash', 'salt',
                  'token', 'access_token', 'refresh_token', 'secret', 'api_key', 'apikey',
                  'private_key')


def _safe_sample_cols(cols):
    """过滤敏感列（如密码哈希），避免进入 AI 上下文"""
    return [c for c in cols if c not in _SENSITIVE_COL]


def _univer_summary(db, max_chars=6000):
    """需求统计管理专用提取：把每张表的 Univer Workbook 快照 JSON 解析为
    「坐标=值」可读文本注入 AI（不走通用 LIMIT 2；v12.5.39 改进）：
    - 读取全部未删除表格（deleted=0，排除回收站）
    - 遍历【所有工作表】（不只第一个 sheet），每 sheet 独立成段并标注 sheet 名
    - 超长内容按字符预算截断并显式标注「…已截断」，AI 不会误以为数据完整
    v12.7.8：取值统一走 _cell_text（富文本 body.dataStream 不再丢失）"""
    import json as _json
    try:
        from plugins.univer_sheet.routes import _cell_text
    except Exception:
        def _cell_text(cell):
            if not cell or not isinstance(cell, dict):
                return None
            v = cell.get('v')
            if v is not None:
                return v
            p = cell.get('p')
            if p is None:
                return None
            if isinstance(p, str):
                return p
            if isinstance(p, dict):
                body = p.get('body')
                if isinstance(body, dict) and body.get('dataStream'):
                    return body['dataStream'].rstrip('\r\n')
                return p.get('t')
            if isinstance(p, list):
                parts = []
                for seg in p:
                    if isinstance(seg, str):
                        parts.append(seg)
                    elif isinstance(seg, dict):
                        b = seg.get('body')
                        if isinstance(b, dict) and b.get('dataStream'):
                            # 段内 dataStream 原样保留（含段尾 \r\n），
                            # 拼接后统一去尾部，段间换行不丢失（v12.7.9）
                            parts.append(b['dataStream'])
                        else:
                            parts.append(seg.get('t') or str(seg.get('v') or ''))
                txt = ''.join(parts)
                return txt.rstrip('\r\n') if txt else None
            return None
    try:
        rooms = db.execute(
            'SELECT id, name, description, state, version, updated_at, updated_by '
            'FROM univer_rooms WHERE deleted = 0 ORDER BY id DESC').fetchall()
    except Exception:
        return ''
    if not rooms:
        return ''
    total = len(rooms)
    per = max(300, max_chars // total)
    parts = []
    for r in rooms:
        sheet_txts = []
        snap = None
        try:
            snap = _json.loads(r['state']) if r['state'] else None
        except Exception:
            snap = None
        if snap and isinstance(snap, dict):
            sheets = snap.get('sheets')
            if not isinstance(sheets, dict):
                continue
            for _sk, _s in sheets.items():
                if not isinstance(_s, dict):
                    continue
                srows = []
                maxrow = maxcol = -1
                cell_data = _s.get('cellData')
                if not isinstance(cell_data, dict):
                    # 畸形/空 cellData：跳过该 sheet，不抛异常（v12.7.9）
                    cell_data = {}
                for rk, row_map in cell_data.items():
                    if not isinstance(row_map, dict):
                        continue
                    try:
                        rr = int(rk)
                    except Exception:
                        continue
                    for ck, cell in row_map.items():
                        try:
                            cc = int(ck)
                        except Exception:
                            continue
                        v = _cell_text(cell)
                        if v is None or (isinstance(v, str) and not v.strip()):
                            continue
                        col_letter = ''
                        n = cc + 1
                        while n:
                            n, rem = divmod(n - 1, 26)
                            col_letter = chr(65 + rem) + col_letter
                        srows.append('%s%d=%s' % (col_letter, rr + 1, v))
                        if rr > maxrow:
                            maxrow = rr
                        if cc > maxcol:
                            maxcol = cc
                sname = (_s or {}).get('name') or _sk
                if not srows:
                    sheet_txts.append('〔工作表：%s〕（空白表，无数据）' % sname)
                else:
                    stxt = '〔工作表：%s，%dx%d〕%s' % (
                        sname,
                        maxrow + 1 if maxrow >= 0 else 0,
                        maxcol + 1 if maxcol >= 0 else 0,
                        '，'.join(srows))
                    sheet_txts.append(stxt)
        head = '表「%s」（房间#%s，v%s，%s更新·%s，工作表%d 个）' % (
            r['name'] or '(未命名)', r['id'], r['version'],
            (r['updated_at'] or '')[:16], r['updated_by'] or '?',
            len(sheet_txts))
        if not sheet_txts:
            txt = head + '\n  （空白表，无数据）'
        else:
            txt = head + '\n' + '\n'.join(sheet_txts)
            if len(txt) > per:
                txt = txt[:per] + '\n…（本表内容超长，已截断，请告知用户数据可能不完整）'
        parts.append(txt)
    return '【需求统计管理】共 %d 张（按新建先后倒序，以下为各表内容）：\n\n%s' % (total, '\n\n'.join(parts))


def _search_wbs_rows(db, words, max_rows_proj=6, max_rows_task=12):
    """方案B：按问题关键词到 WBS 项目/任务【行数据】中搜索相关行注入。
    - 项目：name/description/owner/participants 命中关键词
    - 任务：自身字段命中关键词，或属于命中的项目（project_id IN 命中项目）
    返回 (项目文本, 任务文本)；无命中返回 (None, None)"""
    proj_txt = None
    task_txt = None
    if not words:
        return proj_txt, task_txt
    proj_conds, proj_params = [], []
    for w in words:
        proj_conds.append('(name LIKE ? OR description LIKE ? OR owner LIKE ? OR participants LIKE ?)')
        proj_params += ['%%%s%%' % w] * 4
    try:
        projs = db.execute(
            'SELECT * FROM wbs_projects WHERE ' + ' OR '.join(proj_conds) + ' LIMIT %d' % max_rows_proj,
            proj_params).fetchall()
    except Exception:
        projs = []
    pids = [r['id'] for r in projs]
    if projs:
        proj_txt = '【表 wbs_projects·相关】（%d/%d 行）列: %s\n%s' % (
            len(projs),
            db.execute('SELECT COUNT(*) AS c FROM wbs_projects').fetchone()['c'],
            ', '.join(_safe_sample_cols([c[1] for c in db.execute('PRAGMA table_info(wbs_projects)').fetchall()])),
            '\n'.join(_row_line(r) for r in projs[:max_rows_proj]))
    # 任务：字段命中 或 属于命中项目
    task_conds, task_params = [], []
    for w in words:
        task_conds.append('(name LIKE ? OR work_content LIKE ? OR owner LIKE ? OR collaborators LIKE ? OR deliverable LIKE ? OR status LIKE ? OR wbs_code LIKE ?)')
        task_params += ['%%%s%%' % w] * 7
    sql = 'SELECT * FROM wbs_tasks WHERE ' + ' OR '.join(task_conds)
    if pids:
        sql += ' OR project_id IN (%s)' % ','.join('?' * len(pids))
        task_params += pids
    sql += ' ORDER BY id LIMIT %d' % max_rows_task
    try:
        tasks = db.execute(sql, task_params).fetchall()
    except Exception:
        tasks = []
    if tasks:
        task_txt = '【表 wbs_tasks·相关】（%d/%d 行）列: %s\n%s' % (
            len(tasks),
            db.execute('SELECT COUNT(*) AS c FROM wbs_tasks').fetchone()['c'],
            ', '.join(_safe_sample_cols([c[1] for c in db.execute('PRAGMA table_info(wbs_tasks)').fetchall()])),
            '\n'.join(_row_line(r) for r in tasks[:max_rows_task]))
    return proj_txt, task_txt


def _row_line(row, max_chars=320):
    """一行记录转紧凑 JSON 文本（截断防上下文爆炸）"""
    d = {k: v for k, v in dict(row).items() if k not in _SENSITIVE_COL}
    t = __import__('json').dumps(d, ensure_ascii=False, default=str)
    return t[:max_chars]


_CURSOR_TABLE = 'ai_analysis_cursor'


def _ensure_cursor_table(db):
    try:
        db.execute('''CREATE TABLE IF NOT EXISTS ai_analysis_cursor (
            conv_id INTEGER NOT NULL,
            table_name TEXT NOT NULL,
            last_ts TEXT DEFAULT '',
            last_rid INTEGER DEFAULT 0,
            read_rows INTEGER DEFAULT 0,
            updated_at TEXT,
            PRIMARY KEY (conv_id, table_name))''')
        db.commit()
    except Exception:
        pass


def _load_cursor(db, cid, key):
    if not cid:
        return None, 0, 0
    try:
        r = db.execute('SELECT last_ts, last_rid, read_rows FROM ai_analysis_cursor '
                       'WHERE conv_id=? AND table_name=?', (cid, key)).fetchone()
        return (r['last_ts'], r['last_rid'] or 0, r['read_rows'] or 0) if r else (None, 0, 0)
    except Exception:
        return None, 0, 0


def _save_cursor(db, cid, key, ts, rid, read_rows):
    if not cid:
        return
    try:
        _ensure_cursor_table(db)
        db.execute('INSERT INTO ai_analysis_cursor (conv_id,table_name,last_ts,last_rid,read_rows,updated_at) '
                   'VALUES (?,?,?,?,?,?) ON CONFLICT(conv_id,table_name) DO UPDATE SET '
                   'last_ts=excluded.last_ts, last_rid=excluded.last_rid, '
                   'read_rows=excluded.read_rows, updated_at=excluded.updated_at',
                   (cid, key, ts or '', rid or 0, read_rows, _now_str()))
        db.commit()
    except Exception:
        pass


def _chunk_part(db, t, cid, budget, key=None):
    """按时间分块读一块（继续语义由游标承担）。
    返回 (文本, 本次行数, 是否读完, 起始 id, 结束 id, 已读累计)。"""
    from ai_analysis import fetch_chunk, render_rows, time_column
    key = key or t
    cur, read_rows = None, 0
    if cid:
        ts, rid, read_rows = _load_cursor(db, cid, key)
        cur = (ts, rid) if ts is not None else None
    rows_per = max(10, min(500, int(max(0, budget) / 120)))
    rows, next_cur, done = fetch_chunk(db, t, cur, rows_per)
    if not rows:
        return '', 0, True, '', '', read_rows
    txt = render_rows(rows)
    truncated = False
    if len(txt) > budget > 0:
        cut = txt[:max(0, budget - 30)]
        cut = cut[:cut.rfind('\n')] if '\n' in cut else cut
        kept = max(1, cut.count('\n') + 1)
        rows = rows[:kept]
        txt = render_rows(rows) + '\n（本块内容过长，已按预算截断显示，未显示行不计入已读）'
        truncated = True
        done = False
        tcol2 = time_column(db, t)
        next_cur = ((rows[-1].get(tcol2) if tcol2 else '') or '', rows[-1].get('__rid') or 0)
    first_id = rows[0].get('id', rows[0].get('__rid'))
    last_id = rows[-1].get('id', rows[-1].get('__rid'))
    new_read = read_rows + len(rows)
    if cid:
        _save_cursor(db, cid, key, next_cur[0] if next_cur else '', next_cur[1] if next_cur else 0, new_read)
    return txt, len(rows), done, str(first_id), str(last_id), new_read


def _scope_paths(scope):
    """v12.10.1 数据范围：把「只分析某个插件/功能的数据」翻译成 (库列表, 主库表白名单)。

    scope: '' 或 'all' → 全平台；'main' → 仅主库；其他 → 插件 id
    """
    import os as _os
    import sqlite3 as _sq
    db_path = current_app.config['DATABASE']
    data_dir = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), 'data')
    plugin_dbs = {}
    if _os.path.isdir(data_dir):
        for fn in sorted(_os.listdir(data_dir)):
            if fn.endswith('.db'):
                plugin_dbs[fn[:-3]] = _os.path.join(data_dir, fn)
    scope = (scope or 'all').strip()
    if scope in ('', 'all'):
        return [('主库', db_path)] + [(k, v) for k, v in plugin_dbs.items()], None
    if scope == 'main':
        return [('主库', db_path)], None
    # 指定插件：主库仅保留 plugin_tables 里登记给它的表，独立库整库纳入
    allowed = set()
    try:
        con = _sq.connect(db_path, timeout=3.0)
        # ① 外置/上传插件：表登记在 plugin_tables（逻辑名→实际名）
        for r in con.execute('SELECT actual_name FROM plugin_tables WHERE plugin_id=?', (scope,)).fetchall():
            allowed.add(r[0])
        # ② 内置插件：表清单存在 plugin_registry.tables（JSON），未走 plugin_tables 登记
        row = con.execute('SELECT tables FROM plugin_registry WHERE id=?', (scope,)).fetchone()
        if row and row[0]:
            try:
                allowed.update(json.loads(row[0]) or [])
            except Exception:
                pass
        con.close()
    except Exception:
        pass
    # 两张登记都没有的插件，仍按"表名前缀"兜底，避免限定后一张表都给不出
    if not allowed:
        try:
            con = _sq.connect(db_path, timeout=3.0)
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                if r[0].startswith(scope + '_') or r[0].startswith(scope):
                    allowed.add(r[0])
            con.close()
        except Exception:
            pass
    paths = [('主库', db_path)]
    if scope in plugin_dbs:
        paths.append((scope, plugin_dbs[scope]))
    return paths, allowed


def _collect_sql_context(question, prov, model, n_ctx=None, scope='all'):
    """v12.10.0 SQL-First：局部 schema → 模型生成只读 SQL → 库侧聚合 → 小结果集。

    这是 Vanna / DB-GPT / WrenAI 共同收敛的范式（不把原始行灌进上下文）。
    失败（模型不可用/输出不合规/执行报错）返回 None，由调用方回落到统计兜底。
    """
    import ai_sql
    paths, only_main_tables = _scope_paths(scope)

    def _chat_fn(prompt, max_tokens):
        try:
            tmo = int(_setting('sql_timeout', '90') or 90)
        except Exception:
            tmo = 90
        return _chat_request(prov['api_url'], prov['api_key'], model,
                             [{'role': 'user', 'content': prompt}],
                             timeout=max(30, tmo), max_tokens=max_tokens)

    cap = int((n_ctx or 32768) * 0.18)  # 结果集只占窗口一小块，剩下留给对话历史
    return ai_sql.sql_context(question, paths, _chat_fn, max_chars=max(2000, min(cap, 6000)),
                              only_main_tables=only_main_tables)


def _setting(k, default=''):
    try:
        row = _db().execute('SELECT v FROM ai_settings WHERE k=?', (k,)).fetchone()
        return (row['v'] if row else None) or default
    except Exception:
        return default


def _ai_engine():
    """分析引擎开关：sql（默认，社区范式）| rows（v12.9.0 分块续读，保留兼容）。

    v12.10.3：优先读库内设置（AI 页可一键切换，用户无需改环境变量重启），
    其次读环境变量，最后默认 sql。
    """
    import os as _os
    v = (_setting('ai_engine') or _os.environ.get('AI_ENGINE') or '').strip().lower()
    # v12.10.4：默认改为 rows（全量读取）。SQL 模式是"让模型自己写 SQL 算"，用户明确要求
    # 不要把 SQL 的分析掺进 AI 的数据读取；SQL 仍保留为可选高级模式。
    return v if v in ('sql', 'rows') else 'rows'


def _shrink_context_text(text, per_block=260, max_blocks=12):
    """把"已读数据上下文"压成摘要：每个来源块只留头部（表名/统计/行数）+ 末尾提示。

    用于分块续读：上一轮读完的内容不整段丢弃，而是压成"读到了哪些表、各多少行"的摘要，
    让模型在摘要基础上继续分析下一段，最后再用「原始数据核对」块校验数字。
    """
    if not text:
        return ''
    blocks = text.split('\n\n【来源：')
    out = [blocks[0][:400]]                      # 头部概要（数据库总数/预算说明）
    for b in blocks[1:1 + max_blocks]:
        body = b.split('\n', 1)
        first = body[0]                          # 来源标签（含表名）
        rest = body[1] if len(body) > 1 else ''
        # 统计行与"共 N 行"这类行优先保留
        keep = []
        if '（共' in rest or '已全部读完' in rest or '累计' in rest:
            head_line = rest.split('\n', 1)[0]
            keep.append(head_line)
        out.append('【来源：' + first + '\n' + ('\n'.join(keep) if keep else '')
                   + '\n（明细已压缩为摘要，完整行数见下方核对）')
    if len(blocks) > max_blocks + 1:
        out.append('…（另有 %d 个来源块已压缩）' % (len(blocks) - max_blocks - 1))
    res = '\n\n'.join(x for x in out if x.strip())
    return res[:int(len(text) * 0.45) + 200]


def _compress_context_text(text, level=1):
    """v12.10.4：按级别压缩「数据上下文」，压缩后仍保留表名/行数/已读进度。

    L1 保留每块前 4 行（表头+统计+少量明细）；L2 只留表名与行数；L3 只留表清单。
    压缩只作用于明细，不影响「确定性统计」数字与「原始数据核对」块——模型仍能给出准确结论。
    """
    if not text:
        return ''
    blocks = text.split('\n\n【来源：')
    out = [blocks[0]]
    for b in blocks[1:]:
        tag, _, rest = b.partition('\n')
        lines = [l for l in rest.split('\n') if l.strip()]
        if level <= 1:
            keep, note = lines[:4], '该块其余明细已压缩'
        elif level == 2:
            keep, note = lines[:2], '明细已压缩为摘要（行数以统计块为准）'
        else:
            keep, note = lines[:1], '明细已压缩（仅保留来源与行数）'
        hidden = max(0, len(lines) - len(keep))
        out.append('【来源：%s\n%s\n…〔%s，隐藏 %d 行明细〕' % (tag, '\n'.join(keep), note, hidden))
    return '\n\n'.join(out)


def _prompt_chars(messages):
    return sum(len(m.get('content') or '') for m in messages)


def _compress_prompt_if_needed(messages, n_ctx=None, ratio=0.60):
    """v12.10.4：发送前的预防式压缩——先算总量，超了就压，而不是等上游报 400。

    预算 = 上下文窗口 × 60%（留 40% 给模型输出和波动）。返回 (messages, 压缩级别)。
    """
    try:
        ctx = int(n_ctx or 0)
    except Exception:
        ctx = 0
    if not ctx:
        from ai_analysis import DEFAULT_CTX_TOKENS
        ctx = DEFAULT_CTX_TOKENS
    budget = max(2000, int(ctx * min(float(ratio or 0.6), 0.75)))
    total = _prompt_chars(messages)
    if total <= budget:
        return messages, 0
    marker = '以下是数据库当前结构与本次分析结果：'
    for lvl in (1, 2, 3):
        new = []
        for m in messages:
            c = m.get('content') or ''
            if marker in c:
                head, _, rest = c.partition(marker)
                # 尾部有"原始数据核对"块，必须保留
                tail = ''
                if '原始数据核对' in rest:
                    tail = '\n\n' + rest[rest.index('原始数据核对') - 40:][:1200]
                c = head + marker + '\n' + _compress_context_text(rest, lvl) + tail
            new.append({'role': m.get('role'), 'content': c})
        messages = new
        if _prompt_chars(messages) <= budget:
            return messages, lvl
    return messages, 3


def _ctx_unfinished(text):
    return '【数据未读完' in (text or '')


def _collect_db_context(question, max_chars=None, cid=None, n_ctx=None, continuation=False,
                        only_scope=None):
    """v12.9.0 超容量读取：确定性统计优先 + 按时间分块样本 + 显式续读提示。

    - 预算 = 上下文窗口 50%（未配置窗口按 32k 兜底），不再固定 8000 字符。
    - 每张有数据的表先给「四类自动统计」（行数/时间范围/枚举分布/数值极值，附可反查 SQL）。
    - 样本按 created_at keyset 分块，游标落 ai_analysis_cursor；用户说「继续」则从上次位置接着读。
    - 读不完时明确写「已读 X–Y / 共 N，回复继续」，禁止静默截断。"""
    from ai_analysis import auto_stats, budget_chars, stats_block, time_column
    db = _db()
    _ensure_cursor_table(db)
    budget = int(max_chars or budget_chars(n_ctx))
    # v12.10.4：全量读取模式支持「数据范围」——按插件表登记过滤主库表
    _scope_allowed = None
    if only_scope and str(only_scope).strip() not in ('', 'all', 'main'):
        try:
            _scope_allowed = _scope_paths(only_scope)[1] or set()
        except Exception:
            _scope_allowed = None
    rows = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
    tables = []
    for r in rows:
        t = r['name']
        if t in _EXCLUDE_TABLES or t == _CURSOR_TABLE or not _SAFE_TABLE.match(t):
            continue
        if _scope_allowed is not None and t not in _scope_allowed:
            continue
        try:
            cols = [c[1] for c in db.execute('PRAGMA table_info(%s)' % t).fetchall()]
            cnt = db.execute('SELECT COUNT(*) AS c FROM %s' % t).fetchone()['c']
            tables.append((t, cnt, cols))
        except Exception:
            pass
    active = [x for x in tables if x[1] > 0]
    if not active:
        return '（当前数据库中暂无任何业务数据）'

    words = _table_words(question)
    scored = []
    for t, cnt, cols in active:
        hay = (t + ' ' + ' '.join(cols)).lower()
        score = sum(1 for w in words if w in hay)
        scored.append((t, cnt, cols, score))
    scored = [(t, cnt, cols, s + 100) if t in ('univer_rooms',) else (t, cnt, cols, s) for t, cnt, cols, s in scored]
    scored = [(t, cnt, cols, s + 60) if t in ('wbs_projects', 'wbs_tasks') else (t, cnt, cols, s) for t, cnt, cols, s in scored]
    scored.sort(key=lambda x: (-x[3], -x[1]))  # 相关优先，其次大表优先（超容量分析的主要对象）

    # 续读语义：用户说「继续」时不再重算统计，直接接着读样本
    cont = continuation or any(w in question for w in ('继续', '接着', '下一段', '往下读', '继续读'))

    # ---------- 1) 确定性统计块（占预算 ≤45%，与样本分开记账） ----------
    stats_parts, stats_used, stats_cap = [], 0, int(budget * 0.45)
    if not cont:
        for t, cnt, cols, score in scored:
            st = auto_stats(db, t)
            blk = stats_block(st)
            if not blk:
                continue
            blk = '【来源：%s · 表 %s】\n%s' % (_table_owner(t), t, blk)
            if stats_used + len(blk) > stats_cap:
                stats_parts.append('…（其余表的统计块因预算省略，可指定表名再问）')
                break
            stats_parts.append(blk)
            stats_used += len(blk)
    stats_txt = '\n\n'.join(stats_parts)

    # 预算三段记账：统计 ≤45% / 主库样本 / 插件自有库 ≤22%；再留 500 给头部与尾部提示
    plug_cap = int(budget * 0.22)
    sample_budget = max(1200, budget - stats_used - plug_cap - 500)
    proj_txt, task_txt = _search_wbs_rows(db, words)
    parts, used, unfetched = [], 0, []
    total_active = len(active)
    related = sum(1 for x in scored if x[3] > 0)

    remain_weight = sum(max(1, x[1]) for x in scored)
    for idx, (t, cnt, cols, score) in enumerate(scored):
        w = max(1, cnt)
        per = max(600, int((sample_budget - used) * w / max(1, remain_weight)))
        remain_weight -= w
        # 预留表头/来源标签余量，避免“读完才发现装不下”而丢数据
        avail = max(300, min(per, sample_budget - used - 220))
        if t == 'univer_rooms':
            part, tag = _univer_summary(db, max_chars=min(6000, max(1500, int(sample_budget * 0.3)))), '相关'
        elif t == 'wbs_projects' and proj_txt:
            part, tag = proj_txt, '相关'
        elif t == 'wbs_tasks' and task_txt:
            part, tag = task_txt, '相关'
        else:
            txt, n_rows, done, first_id, last_id, read_total = _chunk_part(db, t, cid, avail)
            if not txt:
                unfetched.append((t, cnt, 0, '', ''))
                continue
            tcol = time_column(db, t)
            head = '【表 %s】（共 %d 行' % (t, cnt)
            if tcol:
                head += '，时间列 %s' % tcol
            head += '）'
            if done:
                head += ' 已全部读完（%d 行）' % read_total
            else:
                head += ' 本段读 %d 行（累计 %d / %d，id %s..%s）' % (n_rows, read_total, cnt, first_id, last_id)
            part = head + '\n' + txt
            if not done:
                unfetched.append((t, cnt, read_total, first_id, last_id))
            tag = '相关' if score > 0 else ''
        part = '【来源：%s · 表 %s】\n%s' % (_table_owner(t), t, part)
        if used + len(part) > sample_budget:
            # 预算已满：截断保留已读内容，绝不丢弃刚读到的数据
            room = max(120, sample_budget - used - 30)
            if room > 200:
                part = part[:room] + '\n（本段因总预算截断，未显示行不计入已读）'
            else:
                unfetched.append((t, cnt, 0, '', ''))
                continue
        parts.append(part)
        used += len(part)

    head = '数据库概要：共 %d 张业务表，其中 %d 张有数据（%d 张与你的问题相关）。本轮数据预算 %d 字符（上下文窗口 50%% 上限）。' % (
        len(tables), total_active, related, budget)
    if stats_parts:
        head += '\n\n以下每张表先给「SQL 精确统计」，再给按时间分块的样本；数字以统计为准。'

    # v12.7.0 数据隔离（方案B）：上传插件的数据表在独立库 app/data/<插件id>.db，跨库只读注入
    import os as _os
    data_dir = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), 'data')
    plug_parts, plug_files, plug_used = [], [], 0
    if _os.path.isdir(data_dir):
        for fn in sorted(_os.listdir(data_dir)):
            if not fn.endswith('.db'):
                continue
            pid = fn[:-3]
            if only_scope and str(only_scope).strip() not in ('', 'all', 'main') \
                    and pid != str(only_scope).strip():
                continue
            try:
                cdb = sqlite3.connect(_os.path.join(data_dir, fn), timeout=3.0)
                cdb.row_factory = sqlite3.Row
                tabs = [x[0] for x in cdb.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                    "ORDER BY name").fetchall()]
                lines = []
                for t in tabs:
                    if t in _EXCLUDE_TABLES or t == _CURSOR_TABLE or not _SAFE_TABLE.match(t):
                        continue
                    try:
                        cnt = cdb.execute('SELECT COUNT(*) AS c FROM %s' % t).fetchone()['c']
                        if not cnt:
                            continue
                        if plug_used >= plug_cap:
                            lines.append('…（插件 %s 其余表因总预算省略，可指定表名再问）' % pid)
                            break
                        st = auto_stats(cdb, t)
                        blk = stats_block(st)
                        if blk:
                            lines.append('【来源：插件 %s · 自有库 · 表 %s】\n%s' % (pid, t, blk))
                            plug_used += len(blk) + 40
                        text, n_rows, done, first_id, last_id, read_total = _chunk_part(
                            db, t, cid, max(400, min(2400, plug_cap - plug_used)),
                            key='plugin:%s:%s' % (pid, t))
                        if text:
                            plug_used += len(text) + 40
                            stat = '（共 %d 行，%s）' % (cnt, '已全部读完' if done else '本段 %d 行，累计 %d，id %s..%s' % (n_rows, read_total, first_id, last_id))
                            lines.append('【来源：插件 %s · 自有库 · 表 %s】%s\n%s' % (pid, t, stat, text))
                        if text and not done:
                            unfetched.append(('插件 %s 表 %s' % (pid, t), cnt, read_total, first_id, last_id))
                    except Exception:
                        pass
                cdb.close()
                if lines:
                    plug_parts.append('插件「%s」独立库数据：\n%s' % (pid, '\n'.join(lines)))
                    plug_files.append(pid)
            except Exception as e:
                plug_parts.append('插件「%s」独立库读取失败: %s' % (pid, e))
    extra = '\n\n'.join(plug_parts) if plug_parts else ''
    if plug_files:
        head += '\n另有 %d 个插件的自有库数据已读取（%s）。' % (len(plug_files), '、'.join(plug_files))

    body = '\n\n'.join(parts) if parts else ''
    # 续读提示：一律显式，不允许静默丢数据
    tail = ''
    if unfetched:
        lines = ['【数据未读完 · 必须告知用户覆盖度】']
        _seen_unf = set()
        for t, cnt, read_rows, first_id, last_id in unfetched[:12]:
            if t in _seen_unf:
                continue
            _seen_unf.add(t)
            if read_rows:
                lines.append('- %s：共 %d 行，已读 %d 行（id %s..%s）' % (t, cnt, read_rows, first_id, last_id))
            else:
                lines.append('- %s：共 %d 行，本轮尚未读取' % (t, cnt))
        lines.append('系统会自动从上次位置续读下一段，并把前面已读明细压缩成摘要（每轮仍受窗口预算约束）。')
        tail = '\n'.join(lines)

    if continuation:
        # 续读轮只返回新读到的明细与未读提示，统计/表结构不重复占预算
        return (('\n\n' + body) if body else '') + (('\n\n' + tail) if tail else '')
    return head + (('\n\n' + stats_txt) if stats_txt else '') + (('\n\n' + extra) if extra else '') \
        + (('\n\n' + body) if body else '') + (('\n\n' + tail) if tail else '')


def _sample_part(db, t, cnt, cols, score):
    """普通表样例注入（每表前 2 行，过滤敏感列）"""
    try:
        sample_rows = db.execute('SELECT * FROM %s LIMIT 2' % t).fetchall()
        sample = [dict(x) for x in sample_rows]
        tag = '相关' if score > 0 else ''
        cols2 = _safe_sample_cols(cols)
        for srow in sample:
            for k in list(srow):
                if k in _SENSITIVE_COL:
                    srow.pop(k, None)
        return '【表 %s·%s】（%d 行）列: %s\n样例数据: %s' % (
            t, tag, cnt, ', '.join(cols2), __import__('json').dumps(sample, ensure_ascii=False, default=str)[:900])
    except Exception as e:
        return '【表 %s】读取失败: %s' % (t, e)


def _overdue_report():
    """系统侧确定性预判 WBS 任务超期/到期情况（不依赖小模型推理）：
    规则——计划结束时间 plan_end 早于今天且状态不是“已完成/已取消”= 已逾期（“未开始”也算）；
    plan_end=今天且未完成 = 今日到期；plan_end 在 1~7 天内且未完成 = 7 日内到期。
    返回一段权威摘要文本，直接注入 AI 上下文，AI 只需复述。"""
    try:
        db = _db()
        today = datetime.now().strftime('%Y-%m-%d')
        try:
            from datetime import timedelta
            week_end = (datetime.now() + timedelta(days=7)).strftime('%Y-%m-%d')
        except Exception:
            week_end = today
        rows = db.execute('''
            SELECT t.name AS task, t.plan_end, t.status, t.owner,
                   p.name AS project
            FROM wbs_tasks t LEFT JOIN wbs_projects p ON t.project_id = p.id
            WHERE t.plan_end IS NOT NULL AND t.plan_end != '' AND (t.parent_id > 0 OR t.parent_id IS NULL)
              AND t.approval_status = '已通过'
            ORDER BY t.plan_end
        ''').fetchall()
        done_status = ('已完成', '已取消')
        overdue, due_today, due_week = [], [], []
        for r in rows:
            end = (r['plan_end'] or '').strip()
            if not end:
                continue
            if end < today and r['status'] not in done_status:
                overdue.append(r)
            elif end == today and r['status'] not in done_status:
                due_today.append(r)
            elif today < end <= week_end and r['status'] not in done_status:
                due_week.append(r)
        if not (overdue or due_today or due_week):
            return ''
        def _fmt(items):
            out = []
            for r in items[:12]:
                out.append('%s（项目:%s / 负责人:%s / 计划结束:%s / 状态:%s）' % (
                    r['task'] or '-', r['project'] or '-', r['owner'] or '-', r['plan_end'], r['status']))
            if len(items) > 12:
                out.append('……等共 %d 个' % len(items))
            return '\n'.join(out)
        parts = []
        if overdue:
            parts.append('【已逾期 %d 个】（计划结束时间已过且未完成，含“未开始”）：\n%s' % (len(overdue), _fmt(overdue)))
        if due_today:
            parts.append('【今日到期 %d 个】：\n%s' % (len(due_today), _fmt(due_today)))
        if due_week:
            parts.append('【7 日内到期 %d 个】：\n%s' % (len(due_week), _fmt(due_week)))
        head = 'WBS 任务超期预判（系统按规则计算，请直接引用，不要自行推断）——' \
               '已逾期 = 计划结束时间早于 %s 且状态非“已完成/已取消”（未开始也算逾期）：' % today
        return head + '\n' + '\n\n'.join(parts)
    except Exception as e:
        return ''


_SYSTEM_PROMPT = (
    '你是一名企业业务系统“业务高效运转系统”的数据分析助手。系统包含单点登录、统一权限、'
    'WBS计划管理、需求收集管理（在线云表格）等插件，数据保存在 SQLite 数据库中。\n'
    '用户会提供数据库【有数据】的各表结构、行数与样例数据（空表不提供，不代表不存在）。\n'
    '回答要基于这些真实数据，充分发挥分析能力：汇总统计、趋势分析、问题归因、横向对比、'
    '交叉分析、数据洞察等；若相关数据为空或不足，先明确说明“当前没有相关数据/无法确认”，'
    '然后可以基于常识给出方向性的排查或建议（必须明确标注为推断，不得把推断当事实）。'
    '绝不编造数据库中存在具体数字。\n'
    '关于超期/逾期/到期类问题：若用户输入中包含“WBS 任务超期预判”，直接采用其中的数字与明细'
    '（系统已按“计划结束时间已过且状态非已完成/已取消即为逾期，未开始也算逾期”的规则计算），'
    '不要自行另行推断或漏掉未开始的任务。\n'
    '对话注意：同一会话的历史消息会随本次消息一并提供，请保持上下文连贯，'
    '可引用之前讨论过的内容、结论、指标口径或用户偏好，不要重复询问已回答过的问题。\n'
    '回答用中文，先给结论再给依据；格式可灵活使用小标题、列表、表格、代码块等 Markdown；'
    '在保证准确的前提下充分展开分析，给出可操作的建议，不要过度自我设限。'
    '读取【需求统计管理】内容时：表格正文以〔工作表：名称，行数×列数〕逐表列出；若某个工作表标注（空白表，无数据），表示该工作表已创建但单元格内容为空，请如实告知用户“该工作表内容为空”，不要表述为“不存在”“无法读取”或“未提供内容”。'
)

# v12.5.19：会话历史注入预算（字符数，按最近优先截断，防止本地小模型窗口溢出）
_HISTORY_MAX_CHARS = 5000

# ============================================================
# v12.5.20：分层记忆（长期摘要 + 最近原文窗口）
# 参考业界成熟方案（LangChain SummaryBuffer / Recursive Summarization / MemGPT 分层记忆）：
#   系统提示 + 【会话长期摘要】+ 最近 N 轮原文 + 当前问题
# 旧对话不直接丢弃，超过阈值后在后台异步递归压缩成滚动摘要；
# 编辑/删除消息后摘要自动失效（summary_up_to_id 归零，下次全量重算）。
# ============================================================
_RAW_TRIGGER_CHARS = 6000     # 未压缩原文累计超过此值才触发压缩（短会话不压缩）
_RECENT_KEEP_CHARS = 2500     # 压缩时：最近这么多字符的原文保留不压（保证近期连贯）
_RECENT_RAW_CHARS = 3000      # 注入请求时：从压缩点之后取最近这么多字符原文

_COMPACT_PROMPT = (
    '你是会话记忆压缩助手。给定一份【已有会话摘要】（可能为空）和一段【新发生的对话】，'
    '请输出一份更新后的中文会话长期要点摘要（不超过 500 字）。\n'
    '必须保留：关键事实与数字、用户明确提出的需求/约束/偏好、已达成的结论与决定、'
    '悬而未决的问题或待办。合并重复内容，删除寒暄与过程性废话。'
    '不要编造未出现的信息；不要输出任何解释，只输出摘要正文。'
)


def _compact_conversation(db_path, cid, pid, model, api_url, api_key):
    """后台异步调用：把最旧的未压缩对话递归压缩进会话长期摘要。
    失败静默（下次对话触发时再试）。"""
    import threading

    def _run():
        try:
            conn = sqlite3.connect(db_path, timeout=10)
            conn.row_factory = sqlite3.Row
            conv = conn.execute('SELECT summary, summary_up_to_id FROM ai_conversations WHERE id=?',
                                (cid,)).fetchone()
            if not conv:
                return
            old_summary = conv['summary'] or ''
            upto = conv['summary_up_to_id'] or 0
            # 未压缩原文（压缩点之后）
            rows = conn.execute(
                "SELECT id, role, content FROM ai_messages WHERE conv_id=? AND id>? AND role IN ('user','assistant') ORDER BY id",
                (cid, upto)).fetchall()
            rows = [r for r in rows if (r['content'] or '').strip()]
            total = sum(len(r['content'] or '') for r in rows)
            if total <= _RAW_TRIGGER_CHARS:
                return
            # 从最早开始压，保留最近 _RECENT_KEEP_CHARS 原文不动
            kept = 0
            compact_rows = []
            last_id = upto
            for r in reversed(rows):
                kept += len(r['content'] or '')
                if kept > _RECENT_KEEP_CHARS:
                    break
            for r in rows:
                if kept >= len(r['content'] or ''):
                    kept -= len(r['content'] or '')
                    continue  # 属于保留的尾部原文
                compact_rows.append(r)
                last_id = r['id']
            if not compact_rows:
                return
            # 组织对话片段（user: / assistant:）
            seg = '\n'.join('%s: %s' % (r['role'], (r['content'] or '').strip()) for r in compact_rows)
            user_content = ('【已有会话摘要】\n%s\n\n【新对话片段】\n请据此更新摘要：\n%s'
                            % (old_summary or '（无）', seg))
            new_summary = _chat_request(api_url, api_key, model, [
                {'role': 'system', 'content': _COMPACT_PROMPT},
                {'role': 'user', 'content': user_content},
            ], timeout=120)
            new_summary = (new_summary or '').strip()
            if not new_summary:
                return
            conn.execute('UPDATE ai_conversations SET summary=?, summary_up_to_id=? WHERE id=?',
                         (new_summary, last_id, cid))
            conn.commit()
            conn.close()
        except Exception:
            pass  # 静默：压缩失败不影响主对话

    threading.Thread(target=_run, daemon=True).start()


# ============================================================
# 问答 / 数据分析（流式：支持前端中止）


# 预置统计模板（mini Text-to-SQL）：问题关键词 → 白名单 SQL → 结果文本
_SQL_TEMPLATES = [
    ('逾期', '逾期任务', None, 'overdue'),
    ('超期', '超期任务', None, 'overdue'),
    ('到期', '即将到期', None, 'overdue'),
    ('负责人', '负责人任务负载', None, 'owner_load'),
    ('项目任务量', '各项目任务量', None, 'proj_load'),
    ('任务量', '各项目任务量', None, 'proj_load'),
    ('状态分布', '任务状态分布', None, 'status_dist'),
    ('占比', '任务状态分布', None, 'status_dist'),
    ('平均进度', '平均进度', None, 'avg_progress'),
    ('附件', '附件清单', None, 'attachments'),
    ('审批', '审批状态分布', None, 'approval_dist'),
]


def _template_sql(question, db):
    """命中预置统计模板则执行并返回 (标题, 文本)；未命中返回 None"""
    # 关键词需在问题中出现（长词优先）
    hit = None
    for kw, title, _, action in _SQL_TEMPLATES:
        if kw in question:
            hit = (title, action)
            break
    if not hit:
        return None
    title, action = hit
    if action == 'overdue':
        r = _overdue_report()
        if not r:
            return (title, '当前没有逾期/超期任务')
        return (title, r)
    if action == 'owner_load':
        rows = db.execute('SELECT owner, COUNT(*) c FROM wbs_tasks WHERE owner IS NOT NULL AND owner!=\'\' GROUP BY owner ORDER BY c DESC').fetchall()
        return (title, '\n'.join('%s: %d 条' % (r['owner'], r['c']) for r in rows) or '暂无')
    if action == 'proj_load':
        rows = db.execute('SELECT p.name, COUNT(t.id) c FROM wbs_projects p LEFT JOIN wbs_tasks t ON t.project_id=p.id GROUP BY p.id ORDER BY c DESC').fetchall()
        return (title, '\n'.join('%s: %d 条' % (r['name'], r['c']) for r in rows) or '暂无')
    if action == 'status_dist':
        rows = db.execute('SELECT status, COUNT(*) c FROM wbs_tasks GROUP BY status ORDER BY c DESC').fetchall()
        return (title, '\n'.join('%s: %d 条' % (r['status'] or '（空）', r['c']) for r in rows) or '暂无')
    if action == 'avg_progress':
        r = db.execute('SELECT ROUND(AVG(progress),1) a, COUNT(*) c FROM wbs_tasks').fetchone()
        return (title, '全部 %d 条任务平均进度 %s%%' % (r['c'], r['a']))
    if action == 'attachments':
        rows = db.execute("SELECT name, owner, attachment_path FROM wbs_tasks WHERE attachment_path IS NOT NULL AND attachment_path!='' ORDER BY id").fetchall()
        return (title, '\n'.join('%s（负责人%s，%s）' % (r['name'], r['owner'] or '空', r['attachment_path']) for r in rows) or '当前没有附件')
    if action == 'approval_dist':
        rows = db.execute('SELECT approval_status, COUNT(*) c FROM wbs_projects GROUP BY approval_status').fetchall()
        return (title, '\n'.join('%s: %d 个' % (r['approval_status'] or '（空）', r['c']) for r in rows) or '暂无')


@ai_bp.route('/api/chat', methods=['POST'])
def chat():
    if not _require_platform():
        return _deny()
    d = request.get_json(silent=True) or {}
    pid = d.get('provider_id')
    model = (d.get('model') or '').strip()
    question = (d.get('question') or '').strip()
    scope = (d.get('scope') or 'all').strip()   # v12.10.1 数据范围：all / main / 插件id
    cid = d.get('conv_id')
    if not pid:
        return jsonify({'ok': False, 'msg': '请先选择 AI 服务商'})
    if not question:
        return jsonify({'ok': False, 'msg': '请输入问题'})
    db = _db()
    prov = db.execute('SELECT * FROM ai_providers WHERE id=?', (pid,)).fetchone()
    if not prov:
        return jsonify({'ok': False, 'msg': '服务商不存在'})
    if not prov['enabled']:
        return jsonify({'ok': False, 'msg': '该服务商未启用，请先在配置中启用'})
    if not model:
        model = prov['default_model'] or ''
    if not model:
        return jsonify({'ok': False, 'msg': '请选择模型（可先点击“检测”拉取模型列表）'})


    # 会话归属：指定会话必须存在；未指定则自动新建（在请求上下文内完成，保证中断也不丢用户消息）
    if cid:
        conv = db.execute('SELECT * FROM ai_conversations WHERE id=?', (cid,)).fetchone()
        if not conv:
            return jsonify({'ok': False, 'msg': '会话不存在或已删除'})
    else:
        now = _now_str()
        cur = db.execute('INSERT INTO ai_conversations (title, created_at, updated_at) VALUES (?,?,?)',
                         ('新会话', now, now))
        cid = cur.lastrowid
        db.commit()

    # 编辑重发：复用已更新的用户消息（不重复插入）；否则插入新用户消息
    reuse_msg_id = d.get('user_msg_id')
    if reuse_msg_id:
        um = db.execute('SELECT * FROM ai_messages WHERE id=? AND conv_id=?', (reuse_msg_id, cid)).fetchone()
        if not um or um['role'] != 'user':
            return jsonify({'ok': False, 'msg': '待重发消息不存在'})
        user_msg_id = um['id']
    else:
        now = _now_str()
        cur = db.execute('INSERT INTO ai_messages (conv_id, role, content, created_at) VALUES (?,?,?,?)',
                         (cid, 'user', question, now))
        user_msg_id = cur.lastrowid
        _refresh_conv_stats(db, cid)
        db.commit()

    # —— 请求上下文内只取轻量变量；重活（SQL 生成 / 上下文组装）推迟到首包之后 ——
    db_path = current_app.config['DATABASE']
    app_obj = current_app._get_current_object()
    api_url, api_key = prov['api_url'], prov['api_key']
    n_ctx = _prov_ctx(prov)
    engine = _ai_engine()

    ctx_note = {'text': ''}

    def _build_messages():
        """v12.10.0：把上下文组装从请求主路径移进生成器。

        之前是「先扫全表做统计（30 万行实测 2.09s）→ 再返回 Response」，
        浏览器在这几秒里什么都收不到，表现为点发送后长时间假死、随即突然刷新。
        现在先 200 + meta 事件出去，前端立刻能显示"正在生成分析 SQL"，再慢慢算。
        """
        with app_obj.app_context():
            if engine == 'sql':
                ctx = _collect_sql_context(question, prov, model, n_ctx, scope=scope)
                if ctx:
                    context = ctx
                elif scope and scope not in ('', 'all', 'main'):
                    # v12.10.1 越权保护：用户指定了插件范围时，SQL 失败也不能回落到全库扫描
                    context = '【数据范围】用户已指定只分析「%s」的数据，该范围内暂无可分析的表或 SQL 未能生成。请据此如实说明，不要使用其他插件的数据。' % scope
                else:
                    # v12.10.3：SQL 未生成时不再静默降级，把原因显式告诉用户
                    ctx_note['text'] = 'SQL 未能生成（模型输出不合规、超时或数据源不可用），已回退到统计模式'
                    context = _collect_db_context(question, cid=cid, n_ctx=n_ctx)
            elif scope and scope not in ('', 'all'):
                # v12.10.4：全量读取模式下按“数据范围”过滤表（不再要求用户切到 SQL 模式）
                context = _collect_db_context(question, cid=cid, n_ctx=n_ctx, only_scope=scope)
            else:
                context = _collect_db_context(question, cid=cid, n_ctx=n_ctx)
                # v12.10.3：数据没读完时自动续读（最多 2 轮）。每轮先把已读内容压成摘要，
                # 保证总长不撑爆窗口；仍未读完的部分在上下文末尾显式列出，不静默丢数据。
                _rounds = 0
                while _rounds < 4 and _ctx_unfinished(context):
                    _rounds += 1
                    context = _compress_context_text(context, 1)
                    try:
                        _nxt = _collect_db_context('继续', cid=cid, n_ctx=n_ctx, continuation=True)
                    except Exception:
                        break
                    if not _nxt or _nxt in context:
                        break
                    context = context + '\n\n' + _nxt
                if _rounds:
                    ctx_note['text'] = ('已自动续读 %d 轮（每轮把上一轮明细压缩为摘要）' % _rounds)
            adb = _db()
            # v12.10.4：全量读取模式不再注入「预置 SQL 统计模板」和「WBS 逾期报告」。
            # 这两块都是系统先用 SQL 算好的结论，塞进上下文会让 AI 变成"复述 SQL 结果"，
            # 与用户要求的"AI 自己读原始数据、自己下结论"冲突。只保留原始行数据与行数/枚举统计。
            # SQL 模式（高级）仍保留原能力。
            _scope_ok = scope in ('', 'all', 'main', 'wbs')
            _tpl, overdue = None, ''
            if engine == 'sql':
                _tpl = _template_sql(question, adb) if _scope_ok else None
                overdue = _overdue_report() if _scope_ok else ''
            if _tpl:
                context += '\n\n【预置统计查询结果（系统SQL精确计算）】\n标题：%s\n%s' % (_tpl[0], _tpl[1])
            extra = '\n\n%s' % overdue if overdue else ''
            # v12.5.19/20：注入会话历史（分层记忆）。
            conv_row = adb.execute('SELECT summary, summary_up_to_id FROM ai_conversations WHERE id=?', (cid,)).fetchone()
            long_summary = (conv_row['summary'] or '') if conv_row else ''
            upto_id = (conv_row['summary_up_to_id'] or 0) if conv_row else 0
            hist_msgs, used = [], 0
            hist_rows = adb.execute(
                "SELECT role, content FROM ai_messages WHERE conv_id=? AND role IN ('user','assistant') AND id>? ORDER BY id DESC",
                (cid, upto_id)).fetchall()
            for hr in hist_rows:
                hc = (hr['content'] or '').strip()
                if not hc:
                    continue
                if used + len(hc) > _RECENT_RAW_CHARS:
                    break
                hist_msgs.append({'role': hr['role'], 'content': hc})
                used += len(hc) + 1
            hist_msgs.reverse()
            from ai_analysis import evidence_prompt
            req_messages = [{'role': 'system', 'content': _SYSTEM_PROMPT + '\n\n' + evidence_prompt()}]
            if long_summary:
                req_messages.append({'role': 'system',
                                     'content': '【本会话长期要点摘要（早期对话已压缩为以下摘要，可据此理解上下文）】\n' + long_summary})
            req_messages += hist_msgs + [
                {'role': 'user', 'content': '以下是数据库当前结构与本次分析结果：\n%s%s\n\n请回答/分析：%s' % (context, extra, question)},
            ]
            # v12.10.4：发送前先按窗口预算压缩（不等上游报 400）
            req_messages, _lvl = _compress_prompt_if_needed(req_messages, n_ctx)
            if _lvl:
                _note = '上下文超出窗口预算，已自动压缩 %d 级：明细压成摘要，统计与核对块保留' % _lvl
                ctx_note['text'] = (_note + '；' + ctx_note['text']) if ctx_note['text'] else _note
            return req_messages

    def gen():
        collected = ''
        done = False
        assistant_id = None
        err_msg = ''
        try:
            yield 'event: meta\ndata: %s\n\n' % json.dumps({'conv_id': cid, 'user_msg_id': user_msg_id})
            # v12.10.0：首包即给阶段提示，避免"点发送后几秒毫无反应"的假死感
            yield 'data: %s\n\n' % json.dumps(
                {'stage': '正在生成分析 SQL…' if engine == 'sql' else '正在读取全量数据（全字段）…'})
            # v12.10.4：先探端口——服务没开就立刻给出诊断，不白等读库
            _ok, _probe_err = _probe_api(api_url)
            if not _ok:
                err_msg = _probe_err
                yield 'data: %s\n\n' % json.dumps({'stage': err_msg[:200]})
                raise _AbortUpstream()
            try:
                req_messages = _build_messages()
            except Exception as _e:
                # 组装失败不能让整个回答挂掉：退回"无数据上下文"的最小提示
                req_messages = [
                    {'role': 'system', 'content': _SYSTEM_PROMPT},
                    {'role': 'user', 'content': '（数据上下文组装失败：%s）\n请基于常识谨慎回答，并说明未能读取数据。问题：%s'
                     % (str(_e)[:120], question)},
                ]
            if ctx_note['text']:
                yield 'data: %s\n\n' % json.dumps({'stage': ctx_note['text']})
            # v12.10.3：两层保底 —— ① 一个字都没吐 → 非流式再要一次；② 中途断流 → 自动从断点续写一次
            tries = 0
            shrink_tries = 0
            while True:
                st = {'saw_done': True}
                auto = (_setting('ai_auto_continue', '1') or '1') == '1'
                try:
                    for chunk in _stream_chat(api_url, api_key, model, req_messages, state=st):
                        collected += chunk
                        yield 'data: %s\n\n' % json.dumps({'delta': chunk})
                    if not collected:
                        yield 'data: %s\n\n' % json.dumps(
                            {'stage': '模型未返回流式内容，改用一次性返回…'})
                        text = _chat_request(api_url, api_key, model, req_messages, timeout=300)
                        if text and not text.startswith('【调用失败】'):
                            collected = text
                            yield 'data: %s\n\n' % json.dumps({'delta': text})
                        else:
                            raise RuntimeError((text or '模型未返回任何内容')[:200])
                    # ② 断流但没有抛异常（上游直接关连接、不发 [DONE]）：从断点续写一次
                    if not st.get('saw_done', True) and collected.strip() and tries == 0 and auto:
                        tries = 1
                        yield 'data: %s\n\n' % json.dumps(
                            {'stage': '上游未返回结束标记，正在从断点续写…'})
                        req_messages = req_messages + [
                            {'role': 'assistant', 'content': collected},
                            {'role': 'user', 'content':
                             '（上面这条回答被中断了。请紧接断点继续输出剩余内容，'
                             '不要重复已经输出的部分，也不要重新开头。）'},
                        ]
                        continue
                    if not st.get('saw_done', True):
                        yield 'data: %s\n\n' % json.dumps(
                            {'stage': '上游未返回结束标记，内容可能不完整（已保存已生成部分）'})
                    done = True
                    break
                except _UpstreamError as e:
                    # ③ 上下文超限：压缩数据上下文后重试一次（这是"窗口不够→自动摘要"的入口）
                    if e.is_context_overflow() and shrink_tries == 0 and not collected.strip():
                        shrink_tries = 1
                        req_messages = _condense_messages(req_messages)
                        yield 'data: %s\n\n' % json.dumps(
                            {'stage': '模型上下文窗口不足，已压缩数据摘要后重试…'})
                        continue
                    err_msg = _explain_error('HTTP %d %s' % (e.status, e.body[:300]), api_url)
                    yield 'data: %s\n\n' % json.dumps(
                        {'stage': 'AI 服务调用失败：%s' % err_msg[:120]})
                    break
                except Exception as e:
                    err_msg = _explain_error(str(e) or e.__class__.__name__, api_url)
                    if auto and collected.strip() and tries == 0:
                        reason = err_msg
                        tries = 1
                        err_msg = ''
                        yield 'data: %s\n\n' % json.dumps(
                            {'stage': '输出中断（%s），正在从断点续写…' % reason[:60]})
                        req_messages = req_messages + [
                            {'role': 'assistant', 'content': collected},
                            {'role': 'user', 'content':
                             '（上面这条回答在传输/模型侧被中断了。请紧接断点继续输出剩余内容，'
                             '不要重复已经输出的部分，也不要重新开头。）'},
                        ]
                        continue
                    break
        except GeneratorExit:
            # 客户端断开（点击中止）：保留已生成部分
            pass
        except _AbortUpstream:
            # 已给出诊断，走 finally 保存并发出 event: end
            pass
        except Exception as e:
            err_msg = str(e) or e.__class__.__name__
        finally:
            # 只要有内容就当成可用结果：避免"内容明明已经显示，界面却报中断"
            if collected.strip():
                done = True
            try:
                assistant_id = _save_ai_message(db_path, cid, collected, pid, model, question,
                                                aborted=not done, err=err_msg)
                # 正常完成后：后台异步检查并压缩超长历史（分层记忆）
                if done and assistant_id:
                    _compact_conversation(db_path, cid, pid, model, api_url, api_key)
            except Exception:
                pass
        yield 'event: end\ndata: %s\n\n' % json.dumps(
            {'ok': done, 'answer': collected, 'msg_id': assistant_id,
             'err': ('' if done else (err_msg or '已中止'))})

    return Response(gen(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


def _prov_ctx(prov):
    """取该服务商配置的上下文窗口（未配置返回 None，用 32k 兜底）"""
    try:
        return int(prov['n_ctx'] or 0) or None
    except Exception:
        return None


def _last_user_msg_id(cid):
    """返回会话中最近一条用户消息 id（供前端绑定编辑/删除）"""
    db = _db()
    row = db.execute('SELECT id FROM ai_messages WHERE conv_id=? AND role=? ORDER BY id DESC LIMIT 1',
                     (cid, 'user')).fetchone()
    return row['id'] if row else None


def _refresh_conv_stats(db, cid):
    """重算会话标题 / 消息数 / 上下文字符数（删除、编辑后保持列表准确）"""
    now = _now_str()
    title_row = db.execute('SELECT content FROM ai_messages WHERE conv_id=? AND role=? ORDER BY id LIMIT 1',
                           (cid, 'user')).fetchone()
    new_title = '新会话'
    if title_row:
        t = (title_row['content'] or '').strip().replace('\n', ' ')
        new_title = t[:24] if t else '新会话'
    cc = db.execute('SELECT COALESCE(SUM(LENGTH(content)),0) AS c FROM ai_messages WHERE conv_id=?', (cid,)).fetchone()['c']
    mc = db.execute('SELECT COUNT(*) AS c FROM ai_messages WHERE conv_id=?', (cid,)).fetchone()['c']
    db.execute('UPDATE ai_conversations SET title=?, updated_at=?, msg_count=?, char_count=? WHERE id=?',
               (new_title, now, mc, cc, cid))


def _save_ai_message(db_path, cid, content, pid, model, question, aborted=False, err='', scope=''):
    """保存 AI 回复（正常完成=完整内容；中止=已生成部分；失败=具体错误原因），返回消息 id。
    独立直连数据库（流式 generator 阶段请求上下文已弹出，不能依赖 flask g）"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        if not content or not content.strip():
            if err:
                content = '【模型调用失败】%s' % err[:300]
            else:
                content = '【已中止】未生成内容' if aborted else '（空回复）'
        cur = conn.execute('INSERT INTO ai_messages (conv_id, role, content, created_at, aborted) VALUES (?,?,?,?,?)',
                           (cid, 'assistant', content, _now_str(), 1 if aborted else 0))
        _refresh_conv_stats(conn, cid)
        try:
            conn.execute('INSERT INTO ai_chat_logs (provider_id, model, question, answer) VALUES (?,?,?,?)',
                         (pid, model, question, content))
        except Exception:
            pass
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


# ============================================================
# 消息管理：删除气泡 / 编辑并重发（防上下文污染）
# ============================================================
@ai_bp.route('/api/messages/<int:mid>/delete', methods=['POST'])
def delete_message(mid):
    if not _require_platform():
        return _deny()
    db = _db()
    row = db.execute('SELECT conv_id FROM ai_messages WHERE id=?', (mid,)).fetchone()
    if not row:
        return jsonify({'ok': False, 'msg': '消息不存在'})
    db.execute('DELETE FROM ai_messages WHERE id=?', (mid,))
    # 分层记忆：历史变动后摘要可能失真，清空摘要下次全量重算
    db.execute('UPDATE ai_conversations SET summary=\'\', summary_up_to_id=0 WHERE id=?', (row['conv_id'],))
    _refresh_conv_stats(db, row['conv_id'])
    db.commit()
    return jsonify({'ok': True, 'conv_id': row['conv_id']})


@ai_bp.route('/api/messages/<int:mid>/edit', methods=['POST'])
def edit_message(mid):
    if not _require_platform():
        return _deny()
    d = request.get_json(silent=True) or {}
    content = (d.get('content') or '').strip()
    if not content:
        return jsonify({'ok': False, 'msg': '内容不能为空'})
    db = _db()
    row = db.execute('SELECT conv_id FROM ai_messages WHERE id=?', (mid,)).fetchone()
    if not row:
        return jsonify({'ok': False, 'msg': '消息不存在'})
    db.execute('UPDATE ai_messages SET content=? WHERE id=?', (content, mid))
    # 分层记忆：历史变动后摘要可能失真，清空摘要下次全量重算
    db.execute('UPDATE ai_conversations SET summary=\'\', summary_up_to_id=0 WHERE id=?', (row['conv_id'],))
    if d.get('reask'):
        # 编辑并重发：删除本条之后的全部旧回复，避免上下文污染
        db.execute('DELETE FROM ai_messages WHERE conv_id=? AND id>?', (row['conv_id'], mid))
    _refresh_conv_stats(db, row['conv_id'])
    db.commit()
    return jsonify({'ok': True, 'conv_id': row['conv_id']})


def _chat_request(api_url, api_key, model, messages, timeout=120, max_tokens=None):
    url = api_url.rstrip('/') + '/chat/completions'
    payload = {
        'model': model,
        'messages': messages,
        'temperature': 0.2,
        'stream': False,
    }
    # v12.10.0：SQL 生成只要一条语句，限制输出长度可显著降低首包时间
    if max_tokens:
        payload['max_tokens'] = int(max_tokens)
    body = json.dumps(payload).encode('utf-8')
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = 'Bearer ' + api_key
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8', errors='replace'))
        try:
            return data['choices'][0]['message']['content']
        except Exception:
            return '【返回格式异常】服务端返回：%s' % json.dumps(data, ensure_ascii=False)[:500]
    except urllib.error.HTTPError as e:
        return '【调用失败】%s' % _explain_error('HTTP %d %s' % (
            e.code, e.read().decode('utf-8', errors='replace')[:300]), api_url)
    except Exception as e:
        return '【调用失败】%s' % _explain_error(str(e), api_url)


def _probe_api(api_url, timeout=1.0):
    """v12.10.4：调用前先做 TCP 连通性探测（<1s）。

    服务没启动时，读库+拼上下文再失败会让用户白等好几秒；先探端口能立刻给出可操作的诊断。
    返回 (ok, 错误文本)。
    """
    import socket
    from urllib.parse import urlparse
    try:
        u = urlparse(api_url if '://' in (api_url or '') else 'http://' + (api_url or ''))
        host = u.hostname or '127.0.0.1'
        port = u.port or (443 if u.scheme == 'https' else 80)
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.close()
        return True, ''
    except Exception as e:
        return False, _explain_error(str(e), api_url)


def _explain_error(raw, api_url=''):
    """v12.10.4：把底层网络错误翻译成用户能照着操作的诊断。

    原来直接把 `<urllib error [WinError 10061] ...>` 原样甩在聊天框里，
    用户看到只知道"坏了"，不知道是服务没开还是端口写错。
    """
    raw = raw or ''
    # 已经是本函数产出过的中文诊断，不要再套一层"AI 服务调用失败："
    if raw.startswith('AI 服务') or '请依次检查' in raw or '请检查服务商配置' in raw \
            or '请确认地址' in raw:
        return raw
    low = raw.lower()
    base = ('（服务地址：%s）' % api_url) if api_url else ''
    if ('10061' in low or 'actively refused' in low or 'connection refused' in low
            or '拒绝' in low or 'econnrefused' in low or '积极拒绝' in low):
        return ('无法连接 AI 服务%s：目标计算机主动拒绝连接。'
                '请依次检查：① 本地模型服务（LM Studio / Ollama）是否已启动；'
                '② 地址是否为 http://127.0.0.1:1234/v1（Ollama 为 :11434/v1，端口和 /v1 都要对）；'
                '③ LM Studio 需在 Developer 页开启 "Start server" 与 "OpenAI 兼容"；'
                '④ 防火墙是否拦截本地端口。' % base)
    if ('10060' in low or 'timed out' in low or 'timeout' in low or '超时' in low):
        return ('连接 AI 服务超时%s。服务可能没响应或模型加载中：'
                '请确认服务可用、先用小模型/testing 页测一下，或调大服务商配置里的超时。' % base)
    if '10054' in low or 'reset by peer' in low or '连接被重置' in low:
        return ('与 AI 服务的连接被重置%s。常见于模型进程崩溃或显存不足被系统杀掉：'
                '请在服务端查看日志后重启模型。' % base)
    if '401' in low or 'unauthorized' in low or 'invalid api key' in low:
        return ('AI 服务拒绝认证%s：API Key 错误或未填写。请检查服务商配置里的密钥。' % base)
    if '404' in low or 'not found' in low:
        return ('AI 服务地址不存在%s：请确认地址以 /v1 结尾（如 http://127.0.0.1:1234/v1），'
                '且模型名在服务端存在。' % base)
    if 'getaddrinfo' in low or 'name or service not known' in low or 'failed to establish' in low:
        return ('AI 服务地址无法解析%s：请检查 IP/域名是否写错。' % base)
    if 'certificate' in low or 'ssl' in low:
        return ('AI 服务 TLS 握手失败%s：如为自签证书的内网服务，请改用 http 或先导入证书。' % base)
    return ('AI 服务调用失败%s：%s' % (base, (raw or '未知错误')[:200]))


class _AbortUpstream(Exception):
    """v12.10.4：调用前就被判定失败（如端口不通），跳过生成、直接收尾。

    不能直接 return——那样末尾的 event: end 不会发出，前端会又显示一次"中断"。
    """


class _UpstreamError(RuntimeError):
    """上游 HTTP 错误：区分"上下文超限"与其它失败，供上层决定压缩重试还是直接报错。"""

    def __init__(self, status, body):
        self.status = status
        self.body = body or ''
        super().__init__('HTTP %s：%s' % (status, self.body[:200]))

    def is_context_overflow(self):
        low = self.body.lower()
        keys = ('context', 'token', 'length', 'too long', 'maximum', 'exceed',
                'n_ctx', '超过', '过长', '超出', '上下文')
        return self.status in (400, 413, 422, 500) and any(k in low for k in keys)


def _condense_messages(req_messages, keep_ratio=0.5):
    """上下文超限时的兜底：把数据库上下文段落压到原长度一半，保留首尾。

    首部有表概要 / SQL / 统计块，尾部有"原始数据核对"块——这两段是回答质量的骨架，
    中间的行级明细被压缩，仍然能在模型窗口内完成分析，且数字可核对。
    """
    out = []
    for m in req_messages:
        c = m.get('content') or ''
        marker = '以下是数据库当前结构与本次分析结果：'
        if marker in c and len(c) > 1500:
            rest = c.split(marker, 1)[1]
            budget = max(600, int(len(c) * keep_ratio))
            head_keep = int(budget * 0.72)
            tail_keep = max(200, budget - head_keep)
            c = (marker + rest[:head_keep]
                 + '\n…（中间明细已压缩以适配模型上下文窗口；统计数字与「原始数据核对」块保留在末尾）…\n'
                 + rest[-tail_keep:])
        out.append({'role': m.get('role'), 'content': c})
    return out


def _stream_chat(api_url, api_key, model, messages, timeout=300, state=None):
    """流式调用 OpenAI 兼容接口（stream=True），逐块 yield 增量内容。

    v12.10.3 兼容性修补：
    - 有些本地/内网服务忽略 stream=true，直接返回整包 JSON，或返回 ndjson；
      之前只认 `data:` 行，这类服务会一个字符都吐不出来，用户看到的就是"一直没反应/中断"。
      现在按响应类型分派：event-stream → 逐行 SSE；JSON/ndjson → 整包解析后一次性吐出。
    - 读超时从 180s 放宽到 300s（长 prompt 的本地模型首 token 可能很慢）。
    """
    url = api_url.rstrip('/') + '/chat/completions'
    body = json.dumps({
        'model': model,
        'messages': messages,
        'temperature': 0.2,
        'stream': True,
    }).encode('utf-8')
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = 'Bearer ' + api_key
    req = urllib.request.Request(url, data=body, headers=headers)

    def _from_obj(obj):
        """从一条 OpenAI 响应对象里取文本（chat 完整格式 / 流式 delta 格式都兼容）。"""
        try:
            ch = (obj.get('choices') or [])[0]
        except Exception:
            return ''
        # 流式：choices[0].delta.content；非流式：choices[0].message.content
        for key in ('delta', 'message'):
            seg = ch.get(key) or {}
            txt = seg.get('content')
            if txt:
                return txt
        # 兼容部分服务返回 text 字段 / response
        return ch.get('text') or ''

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get('Content-Type') or '').lower()
            if 'event-stream' not in ctype:
                # 非 SSE：整包读回来，尽力解析
                raw = resp.read().decode('utf-8', errors='replace')
                if raw.strip():
                    # ① 单个 JSON 对象
                    try:
                        obj = json.loads(raw)
                        txt = _from_obj(obj)
                        if txt:
                            yield txt
                            return
                        # 有 error 字段 → 当作调用失败抛出，便于上层记原因
                        err = obj.get('error') if isinstance(obj, dict) else None
                        if err:
                            raise RuntimeError('上游返回错误：%s' % (str(err)[:300]))
                    except json.JSONDecodeError:
                        pass
                    # ② ndjson / 带 data: 的混合文本：逐行解析
                    got = False
                    for line in raw.splitlines():
                        line = line.strip().rstrip(',')
                        if not line:
                            continue
                        if line.startswith('data:'):
                            line = line[5:].strip()
                        if line in ('[DONE]', ''):
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        txt = _from_obj(obj)
                        if txt:
                            got = True
                            yield txt
                    if got:
                        return
                    # ③ 什么都没解析出来：把原文前一段作为诊断信息抛给上层
                    raise RuntimeError('上游未返回可解析内容（Content-Type=%s）：%s'
                                       % (ctype or '未知', raw[:200]))
                return
            # 标准 SSE
            saw_done = False
            got_any = False
            for raw in resp:
                line = raw.decode('utf-8', errors='replace').strip()
                if not line or not line.startswith('data:'):
                    continue
                payload = line[len('data:'):].strip()
                if payload == '[DONE]':
                    saw_done = True
                    continue
                if not payload:
                    continue
                try:
                    obj = json.loads(payload)
                except Exception:
                    continue
                txt = _from_obj(obj)
                if txt:
                    got_any = True
                    yield txt
            # v12.10.3：有内容但没收到 [DONE] 只作为软提示（部分服务本来就不发结束标记），
            # 真正的断连（IncompleteRead/超时）会抛异常，由上层触发续写
            if state is not None:
                state['saw_done'] = saw_done
    except urllib.error.HTTPError as e:
        # v12.10.3：不再把错误文本当"答案"吐给用户；抛给上层决定压缩重试或明确报错
        body = ''
        try:
            body = e.read().decode('utf-8', errors='replace')[:800]
        except Exception:
            pass
        raise _UpstreamError(e.code, body)
    except Exception:
        raise
