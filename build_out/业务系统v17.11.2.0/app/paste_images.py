"""文本框贴图（v17.9.40.0）。

口径：
  * 只做「粘贴图片」：在带 data-paste-img 的 textarea 里 Ctrl+V 图片，先上传再插入占位符 [图N]；
  * 正文里存的是 [图N]，图片本体存在 data/paste_uploads/，靠 paste_links 把「哪条记录哪个字段的第 N 张图」
    绑到 token 上，所以正文复制走也不会丢图，导出/资料包能按记录把图带出去；
  * 「先保存再贴」：新建但还没保存的表单没有记录 id，前端会提示先保存。

数据表（首次使用时自建，随插件包一起走，不依赖 db_migrations）：
  paste_images(token, owner, orig_name, stored, mime, size, created_at)
  paste_links(token, ref_type, ref_id, field, seq)
"""
try:
    from timeutil import now_str as _bos_now
    from timeutil import today_str as _bos_today
    from timeutil import fmt as bos_fmt
    from timeutil import TS as BOS_TS
except ImportError:
    from app.timeutil import now_str as _bos_now, today_str as _bos_today, fmt as bos_fmt, TS as BOS_TS
import os
import re
import uuid
import datetime

from flask import Blueprint, request, jsonify, send_file, abort, session
from markupsafe import Markup, escape

bp = Blueprint('paste', __name__)

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'paste_uploads')
ALLOWED = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/gif': 'gif', 'image/webp': 'webp'}
MAX_BYTES = 5 * 1024 * 1024
MAX_PER_TEXT = 5

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS paste_images (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token TEXT UNIQUE,
        owner TEXT DEFAULT '',
        orig_name TEXT DEFAULT '',
        stored TEXT DEFAULT '',
        mime TEXT DEFAULT '',
        size INTEGER DEFAULT 0,
        created_at TEXT DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS paste_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token TEXT,
        ref_type TEXT,
        ref_id INTEGER,
        field TEXT,
        seq INTEGER DEFAULT 0,
        created_at TEXT DEFAULT ''
    )""",
    'CREATE INDEX IF NOT EXISTS idx_paste_links_ref ON paste_links(ref_type, ref_id, field, seq)',
)


def _db():
    from app import get_db
    return get_db()


def ensure():
    db = _db()
    for sql in _SCHEMA:
        try:
            db.execute(sql)
        except Exception:
            pass
    db.commit()


def _now():
    return _bos_now()


# ---------------------------------------------------------------- 上传 / 读取
@bp.route('/api/paste-image', methods=['POST'])
def upload():
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'ok': False, 'msg': '没有收到图片'}), 400
    mime = (f.mimetype or '').lower()
    if mime not in ALLOWED:
        return jsonify({'ok': False, 'msg': '只支持 png / jpg / gif / webp 截图'}), 400
    data = f.read()
    if len(data) > MAX_BYTES:
        return jsonify({'ok': False, 'msg': '单张图不能超过 5MB，请压缩后再贴'}), 400
    if not data:
        return jsonify({'ok': False, 'msg': '图片是空的，请重新复制'}), 400
    token = uuid.uuid4().hex[:16]
    sub = datetime.datetime.now().strftime('%Y%m')
    folder = os.path.join(ROOT, sub)
    os.makedirs(folder, exist_ok=True)
    stored = os.path.join(sub, '%s.%s' % (token, ALLOWED[mime]))
    with open(os.path.join(ROOT, stored), 'wb') as fh:
        fh.write(data)
    ensure()
    db = _db()
    db.execute('INSERT INTO paste_images(token, owner, orig_name, stored, mime, size, created_at) '
               'VALUES (?,?,?,?,?,?,?)',
               (token, session.get('username') or '', f.filename[:120], stored, mime, len(data), _now()))
    db.commit()
    return jsonify({'ok': True, 'token': token, 'url': '/paste-image/%s' % token})


@bp.route('/paste-image/<token>')
def serve(token):
    ensure()
    row = _db().execute('SELECT stored, mime FROM paste_images WHERE token=?', (token,)).fetchone()
    if not row:
        abort(404)
    path = os.path.join(ROOT, row['stored'])
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, mimetype=row['mime'] or 'image/png', conditional=True, max_age=86400)


# ---------------------------------------------------------------- 绑定 / 读取
def form_tokens(form, field):
    """从表单里取某个字段贴进来的图（顺序＝[图1]、[图2]……）。"""
    raw = (form.get(field + '__paste') or '').strip()
    out = []
    for t in re.split(r'[,，\s]+', raw):
        t = t.strip()
        if t and t not in out:
            out.append(t)
    return out[:MAX_PER_TEXT]


def bind(ref_type, ref_id, field, tokens):
    """把这次提交带上的图绑到记录上；没带图就保持原样，带空则解绑。"""
    if not ref_id:
        return
    tokens = [t for t in (tokens or []) if t][:MAX_PER_TEXT]
    if not tokens and field is None:
        return
    ensure()
    db = _db()
    db.execute('DELETE FROM paste_links WHERE ref_type=? AND ref_id=? AND field=?',
               (ref_type, int(ref_id), field))
    for i, t in enumerate(tokens, 1):
        db.execute('INSERT INTO paste_links(token, ref_type, ref_id, field, seq, created_at) '
                   'VALUES (?,?,?,?,?,?)', (t, ref_type, int(ref_id), field, i, _now()))
    db.commit()


def bind_form(form, ref_type, ref_id, fields):
    """只处理表单里真正出现的字段，避免局部保存把别的字段的图清掉。

    v17.10.1.0：编号字段为空但正文里还留着 [图N] 时，说明这次提交把编号弄丢了
    （页面重载、脚本异常等），不能当成「用户把图都删了」去解绑——那会把图静默删掉。
    真正的删除由缩略图上的 × 负责，它会同时删掉正文里的占位符。
    """
    for f in fields:
        if (f + '__paste') in form:
            tokens = form_tokens(form, f)
            text = form.get(f) or ''
            if not tokens and re.search(r'\[图\d{1,2}\]', text):
                continue
            bind(ref_type, ref_id, f, tokens)


def tokens_for(ref_type, ref_id, field):
    try:
        rows = _db().execute('SELECT token FROM paste_links WHERE ref_type=? AND ref_id=? AND field=? '
                             'ORDER BY seq, id', (ref_type, int(ref_id or 0), field)).fetchall()
        return [r['token'] for r in rows]
    except Exception:
        return []


def tokens_of(ref_type, ref_id):
    """该记录所有字段的图（按类型打包/导出时用），返回 [(field, token, stored)]。"""
    try:
        return _db().execute(
            'SELECT l.field AS field, l.token AS token, i.stored AS stored, i.orig_name AS orig_name '
            'FROM paste_links l JOIN paste_images i ON i.token=l.token '
            'WHERE l.ref_type=? AND l.ref_id=? ORDER BY l.field, l.seq, l.id',
            (ref_type, int(ref_id or 0))).fetchall()
    except Exception:
        return []


def copy_files(rows, target_dir):
    """把记录引用的图复制到目标目录，返回复制成功的文件名列表。"""
    import shutil
    out = []
    for r in rows:
        src = os.path.join(ROOT, r['stored'] or '')
        if not os.path.isfile(src):
            continue
        os.makedirs(target_dir, exist_ok=True)
        name = '图_%s_%s' % ((r['field'] or ''), os.path.basename(src))
        try:
            shutil.copy2(src, os.path.join(target_dir, name))
            out.append(name)
        except Exception:
            continue
    return out


def render(text, tokens=None):
    """把 [图N] 渲染成缩略图；没绑到图的占位符原样弱化显示，提示「图片缺失」。"""
    raw = text or ''
    tokens = list(tokens or [])
    parts = []
    last = 0
    for m in re.finditer(r'\[图(\d{1,2})\]', raw):
        idx = int(m.group(1))
        parts.append(escape(raw[last:m.start()]))
        if 1 <= idx <= len(tokens):
            url = '/paste-image/%s' % tokens[idx - 1]
            parts.append(Markup(
                '<a class="qt-paste-fig" href="%s" target="_blank" rel="noopener">'
                '<img src="%s" alt="图%d" loading="lazy"><span>图%d</span></a>'
                % (url, url, idx, idx)))
        else:
            parts.append(Markup('<span class="qt-paste-missing">[图%d · 图片缺失]</span>' % idx))
        last = m.end()
    parts.append(escape(raw[last:]))
    return Markup('').join(parts)
