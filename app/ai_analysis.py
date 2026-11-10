# -*- coding: utf-8 -*-
"""v12.9.0 超容量数据分析引擎（需求二）

三条硬约束：
1. 算数与理解分离：行数 / 时间范围 / 枚举分布 / 数值极值用 SQL 精确计算（本地零成本、100% 准），
   模型只负责解释与归纳。每个统计都带 SQL 原文，结论里的数字可反查。
2. 按时间分块：以 created_at 升序 keyset 游标切块，块与块不重不漏；游标可落盘续读。
3. 单轮预算 ≤ 上下文窗口 50%；超出时禁止静默截断，必须返回「已读 X–Y / 共 N，回复继续」。

不依赖任何外部库，只用 sqlite3，保证轻量插件也能用。
"""

import re

SAFE_TABLE = re.compile(r'^[A-Za-z0-9_]+$')
# 敏感列不参与统计与样例（与 ai_routes 口径一致，避免统计结果把敏感值带进模型）
# v12.10.4：只屏蔽「认证凭据」类字段（密码/密钥/令牌），业务字段全部可见。
# 用户要求"全字段让 AI 看到、不做屏蔽"；手机号/邮箱/身份证等业务属性属于可分析数据，不再过滤。
SENSITIVE_COL = ('password', 'passwd', 'pwd', 'password_hash', 'passwd_hash', 'hash', 'salt',
                 'token', 'access_token', 'refresh_token', 'secret', 'api_key', 'apikey',
                 'private_key')
TIME_COLS = ('created_at', 'created', 'create_time', 'ctime', 'date', 'day',
             'updated_at', 'update_time', 'created_date')
NUM_TYPES = ('INTEGER', 'REAL', 'NUMERIC', 'FLOAT', 'DOUBLE', 'DECIMAL', 'INT', 'BIGINT', 'SMALLINT')
TEXT_TYPES = ('TEXT', 'VARCHAR', 'CHAR', 'NVARCHAR', 'STRING', '')

DEFAULT_CTX_TOKENS = 32768     # 未配置时的兜底窗口（本地模型常见 32k）
BUDGET_RATIO = 0.5             # 单轮数据预算占窗口比例，硬约束 ≤50%
ROW_CHARS = 6000               # v12.10.4：单行上限（原 240），只防单条超长文本撑爆预算，
                               # 不再按字段截断——字段值原样给模型，想看清全貌
ENUM_MAX_DISTINCT = 40         # 枚举字段判定：去重值不超过这个数
ENUM_MAX_RATIO = 0.25          #          且去重值不超过行数的 25%


def ok_table(table):
    return bool(table) and bool(SAFE_TABLE.match(table))


def columns(db, table):
    """表字段：[(name, type)]"""
    if not ok_table(table):
        return []
    try:
        return [(c[1], (c[2] or '').upper()) for c in db.execute('PRAGMA table_info(%s)' % table).fetchall()]
    except Exception:
        return []


def time_column(db, table):
    """探测时间列（优先 created_at）"""
    names = [c[0] for c in columns(db, table)]
    for t in TIME_COLS:
        if t in names:
            return t
    return ''


def count_rows(db, table):
    try:
        return db.execute('SELECT COUNT(*) FROM %s' % table).fetchone()[0]
    except Exception:
        return 0


def budget_chars(n_ctx_tokens=None, ratio=BUDGET_RATIO):
    """单轮数据预算（字符）。中文按 1 字符≈1 token 保守估算，比例不超过 50%。"""
    n = int(n_ctx_tokens or DEFAULT_CTX_TOKENS)
    r = min(float(ratio or BUDGET_RATIO), BUDGET_RATIO)
    return max(1500, int(n * r))


def auto_stats(db, table, enum_limit=10):
    """四类通用自动统计（零配置，插件不用声明指标）：
    ① 总行数 ② 时间范围 ③ 枚举字段 top N 分布 ④ 数值字段求和与极值。
    返回 dict，另带 sqls 列表（每条统计对应的 SQL 原文，供回答反查）。"""
    out = {'table': table, 'rows': 0, 'time_col': '', 'time_min': '', 'time_max': '',
           'enums': [], 'numbers': [], 'sqls': []}
    if not ok_table(table):
        return out
    cols = columns(db, table)
    if not cols:
        return out
    names = [c[0] for c in cols]
    types = dict(cols)
    rows = 0
    try:
        rows = db.execute('SELECT COUNT(*) FROM %s' % table).fetchone()[0]
    except Exception:
        return out
    out['rows'] = rows
    out['sqls'].append('SELECT COUNT(*) FROM %s -- 总行数' % table)
    if not rows:
        return out

    tcol = time_column(db, table)
    if tcol:
        out['time_col'] = tcol
        try:
            mn, mx = db.execute(
                "SELECT MIN(%s), MAX(%s) FROM %s WHERE %s IS NOT NULL AND %s<>''" % (tcol, tcol, table, tcol, tcol)
            ).fetchone()
            out['time_min'], out['time_max'] = (mn or ''), (mx or '')
            out['sqls'].append("SELECT MIN(%s), MAX(%s) FROM %s -- 时间范围" % (tcol, tcol, table))
        except Exception:
            pass

    for n in names:
        if n.lower() in SENSITIVE_COL or n.lower() == 'id' or n.lower().endswith('_id'):
            continue
        t = types.get(n, '')
        # ③ 枚举/分类字段：去重值不多且占比不高
        if t in TEXT_TYPES and n != tcol:
            try:
                d = db.execute("SELECT COUNT(DISTINCT %s) FROM %s WHERE %s IS NOT NULL AND %s<>''"
                               % (n, table, n, n)).fetchone()[0]
                if 0 < d <= min(ENUM_MAX_DISTINCT, max(2, int(rows * ENUM_MAX_RATIO))):
                    rs = db.execute(
                        "SELECT %s AS v, COUNT(*) AS c FROM %s WHERE %s IS NOT NULL AND %s<>'' "
                        "GROUP BY %s ORDER BY c DESC LIMIT ?" % (n, table, n, n, n),
                        (enum_limit,)).fetchall()
                    vals = [{'value': (r[0] if not isinstance(r, tuple) else r[0]),
                             'count': (r[1] if not isinstance(r, tuple) else r[1])} for r in rs]
                    if vals:
                        out['enums'].append({'field': n, 'distinct': d, 'top': vals})
                    out['sqls'].append(
                        "SELECT %s, COUNT(*) FROM %s GROUP BY %s ORDER BY 2 DESC LIMIT %d -- 分布: %s"
                        % (n, table, n, enum_limit, n))
            except Exception:
                pass
        # ④ 数值字段：求和与极值
        elif t in NUM_TYPES:
            try:
                r = db.execute('SELECT SUM(%s), MIN(%s), MAX(%s), AVG(%s) FROM %s'
                               % (n, n, n, n, table)).fetchone()
                if r and r[0] is not None:
                    out['numbers'].append({
                        'field': n, 'sum': r[0], 'min': r[1], 'max': r[2],
                        'avg': round(r[3], 2) if r[3] is not None else None})
                    out['sqls'].append("SELECT SUM(%s), MIN(%s), MAX(%s), AVG(%s) FROM %s -- 数值: %s"
                                       % (n, n, n, n, table, n))
            except Exception:
                pass
    return out


def fetch_chunk(db, table, cursor=None, limit=200):
    """按时间列 keyset 取一块（块间不重不漏）。
    cursor = (last_ts, last_rowid)，首次传 None。
    返回 (rows, next_cursor, done)；rows 为 dict（含 __rid）。"""
    if not ok_table(table) or limit <= 0:
        return [], None, True
    tcol = time_column(db, table) or 'rowid'
    cur_ts, cur_rid = (cursor or ('', 0))
    order = 'COALESCE(%s, \'\')' % tcol if tcol != 'rowid' else 'rowid'
    where = ''
    args = []
    if cursor:
        if tcol == 'rowid':
            where = 'rowid > ?'
            args = [cur_rid]
        else:
            where = "(COALESCE(%s, '') > ?) OR (COALESCE(%s, '') = ? AND rowid > ?)" % (tcol, tcol)
            args = [cur_ts, cur_ts, cur_rid]
    sql = 'SELECT rowid AS __rid, * FROM %s %s ORDER BY %s, rowid LIMIT ?' % (
        table, ('WHERE ' + where) if where else '', order)
    args.append(limit + 1)
    try:
        rs = db.execute(sql, args).fetchall()
    except Exception:
        return [], None, True
    done = len(rs) <= limit
    rs = rs[:limit]
    rows = [dict(r) for r in rs]
    if not rows:
        return [], None, True
    last = rows[-1]
    next_cursor = ((last.get(tcol) if tcol != 'rowid' else '') or '', last.get('__rid') or 0)
    return rows, next_cursor, done


def render_rows(rows, max_row_chars=ROW_CHARS, max_value_chars=2000):
    """全字段渲染：id=1 | 字段=值 | …

    v12.10.4：不再按「每字段 60 字符」截断（旧逻辑会把长备注、JSON 快照、地址等砍成半句，
    模型据此下的结论是错的）。字段值原样输出，只有单值超过 max_value_chars 才标注截断；
    整行的上限只作为极端保护，正常行不会触发。
    """
    lines = []
    for r in rows:
        parts = []
        for k, v in r.items():
            if k in ('__rid', 'id') or str(k).lower() in SENSITIVE_COL:
                continue
            s = '' if v is None else str(v).replace('\n', '\\n').replace('|', '/')
            if len(s) > max_value_chars:
                s = s[:max_value_chars] + '…〔该字段原文 %d 字符，已截断〕' % len(s)
            parts.append('%s=%s' % (k, s))
        line = 'id=%s | ' % r.get('id', r.get('__rid')) + ' | '.join(parts)
        if len(line) > max_row_chars:
            line = line[:max_row_chars] + '…〔本行过长已截断〕'
        lines.append(line)
    return '\n'.join(lines)


def stats_block(st):
    """把统计结果渲染成给模型看的事实块（数字与 SQL 同源，可反查）"""
    if not st or not st.get('rows'):
        return ''
    out = ['【确定性统计 · 表 %s】共 %d 行（SQL 精确计算，不是抽样估算）' % (st['table'], st['rows'])]
    if st.get('time_min') or st.get('time_max'):
        out.append('时间范围（%s）：%s ~ %s' % (st.get('time_col'), st.get('time_min') or '空',
                                              st.get('time_max') or '空'))
    for e in st.get('enums') or []:
        top = '、'.join('%s=%s' % (x['value'], x['count']) for x in e.get('top') or [])
        out.append('字段 %s（去重 %d 种，前 %d）：%s' % (e['field'], e['distinct'],
                                                    len(e.get('top') or []), top))
    for n in st.get('numbers') or []:
        out.append('字段 %s：合计=%s 最小=%s 最大=%s 平均=%s'
                   % (n['field'], n.get('sum'), n.get('min'), n.get('max'), n.get('avg')))
    if st.get('sqls'):
        out.append('可反查 SQL：\n' + '\n'.join('  ' + s for s in st['sqls'][:6]))
    return '\n'.join(out)


def evidence_prompt():
    """结论质量约束（拼进系统提示）"""
    return (
        '【分析质量硬约束】\n'
        '1) 所有数字必须来自给定的「确定性统计」或你实际读到的样本，不得估算；引用统计时说明对应字段。\n'
        '2) 每个结论后面必须附证据：样本记录 id（如 id=1024）或对应 SQL 字段，没有证据的判断一律不写。\n'
        '3) 数据未读完时，必须在开头写明覆盖度（已读 X–Y / 共 N 行），并说明结论只代表已读部分。\n'
        '4) 结论分三级并标注：统计（SQL 直出，确定）/ 归纳（从样本归纳，较可靠）/ 推测（缺数据，需验证）。\n'
        '5) 分块统计加总与整体统计不一致时，以整体 SQL 为准并明确报警，不要强行解释。'
    )
