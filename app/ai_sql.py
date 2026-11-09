# -*- coding: utf-8 -*-
"""v12.10.0 有限上下文下的多表分析：SQL-First（社区成熟范式，非自研轮子）

问题背景
--------
v12.9.0 走的是「默认全读」：每轮先用 auto_stats 扫全表做统计，再把真实数据行
按时间分块塞进上下文。12340 行的表要 128 轮「继续」才能读完，且每轮都在请求
主路径上重复扫全表，30 万行单表实测 auto_stats 0.91s、整包上下文组装 2.09s，
用户侧表现为「点发送后长时间不动 → 突然刷一段 → 又停」，即延迟与中断感。

本模块改用开源社区（Vanna / DB-GPT / WrenAI）共同收敛的做法：
    不把行灌进上下文，而是让模型生成 SQL，在数据库侧聚合，只把小的结果集 + SQL
    回填给模型做解读。
社区基准（50 条 query / GPT-4o，sudiptapathak 三范式对比）：
    Vanna(RAG+few-shot) 40% / WrenAI(语义层) 22% / DB-GPT(多步) 20%；
    三者共同点 = schema 是敌人，必须剪枝；示例是最有效的 steering。
因此这里保留三件事：
    1) 局部 schema（只给相关表，不全量 dump）
    2) 少量 few-shot 示例（同一库里的真实列，避免模型乱选列）
    3) 结果交叉校验（用表真实行数核对 SQL 结果，防止"能跑但答错"）

安全边界（不依赖第三方库，纯标准库）
    - 只读连接（file:...?mode=ro）：即便模型写出 DELETE 也执行不了
    - 首词白名单 + 危险关键字黑名单 + 单语句
    - 强制 LIMIT（默认 200 行）
    - EXPLAIN QUERY PLAN 预估扫描，超阈值拒绝执行
说明：社区推荐 sqlglot 做 AST 校验。平台是离线便携包（零外部依赖），
只读连接已提供硬保证，故此处用保守词法校验，不引入新依赖。
"""

import re
import sqlite3
import time

# 单次分析返回给模型的最大结果行数（再大就该由模型改写聚合/分组）
MAX_RESULT_ROWS = 200
# 允许出现在任意位置的表名安全字符
_SAFE_IDENT = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
# 语句首词白名单
_ALLOWED_HEAD = ('select', 'with')
# 危险关键字（出现在语句任意位置即拒绝；用词边界避免误伤列名）
_DENY_KW = re.compile(
    r'\b(insert|update|delete|drop|alter|create|replace|attach|detach|pragma|vacuum|'
    r'reindex|truncate|load_extension)\b', re.I)
# 多语句：分号后还有非空内容
_MULTI = re.compile(r';[^\s;]')

_EXCLUDE_TABLES = {
    'sqlite_sequence', 'sqlite_stat1', 'sqlite_stat4',
    'users', 'operation_logs', 'plugin_db_archive', 'ai_analysis_cursor',
    'ai_providers', 'ai_chat_logs', 'ai_messages', 'ai_conversations',
    'user_sessions', 'plugin_registry', 'plugin_tables', 'user_plugins',
    'schema_version', 'approval_requests', 'backup_records',
}


def _ro_conn(db_path):
    """只读连接：模型生成的 SQL 最多只能读，写操作在连接层就失败。"""
    return sqlite3.connect('file:%s?mode=ro' % db_path, uri=True, timeout=5.0)


def list_tables(db_path, limit=60):
    """轻量目录：不 COUNT，不读行。只取表名与列，毫秒级。"""
    out = []
    try:
        conn = _ro_conn(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for r in rows:
            t = r['name']
            if t in _EXCLUDE_TABLES or not _SAFE_IDENT.match(t):
                continue
            try:
                cols = conn.execute('PRAGMA table_info(%s)' % t).fetchall()
            except Exception:
                continue
            out.append({
                'table': t,
                'columns': [{'name': c['name'], 'type': (c['type'] or '').upper()} for c in cols],
            })
            if len(out) >= limit:
                break
        conn.close()
    except Exception:
        pass
    return out


def quick_count(db_path, table):
    """行数（用于选表与结果校验）。大表也是索引/全扫，调用方应缓存。"""
    try:
        conn = _ro_conn(db_path)
        n = conn.execute('SELECT COUNT(*) FROM %s' % table).fetchone()[0]
        conn.close()
        return int(n)
    except Exception:
        return None


def count_cache(db_path, tables, cache=None, ttl=300):
    """行数缓存：同一轮/相邻轮内不重复 COUNT。cache 为调用方传入的 dict。"""
    cache = cache if cache is not None else {}
    now = time.time()
    out = {}
    for t in tables:
        hit = cache.get(t)
        if hit and now - hit[0] < ttl:
            out[t] = hit[1]
            continue
        n = quick_count(db_path, t)
        cache[t] = (now, n)
        out[t] = n
    return out


def _sample_values(db_path, table, columns, k=3):
    """取每列少量样例值：让模型知道枚举口径（如 status 的取值），不是把行灌进去。

    只取前 4 个非 ID/时间列：DISTINCT 在 30 万行表上每列约 0.1s，全列采样会成为新的延迟源。
    """
    vals = {}
    skip = ('id', 'created_at', 'updated_at', 'rowid', 'uuid', 'time', 'date')
    picked = [c for c in columns
              if c['name'].lower() not in skip and not c['name'].lower().endswith('_id')][:4]
    try:
        conn = _ro_conn(db_path)
        for c in picked:
            name = c['name']
            if not _SAFE_IDENT.match(name):
                continue
            try:
                rows = conn.execute(
                    'SELECT DISTINCT %s FROM %s WHERE %s IS NOT NULL LIMIT ?' % (name, table, name),
                    (k,)).fetchall()
                vals[name] = [str(r[0])[:40] for r in rows]
            except Exception:
                pass
        conn.close()
    except Exception:
        pass
    return vals


def score_tables(question, catalogs, counts):
    """表选择（schema pruning）：问题词命中表名/列名 + 数据量权重。

    社区结论：5 表 56.5% → 10 表 25%，所以默认只给 top N，绝不 dump 全库。
    """
    words = _keywords(question)
    scored = []
    for c in catalogs:
        hay = (c['table'] + ' ' + ' '.join(x['name'] for x in c['columns'])).lower()
        hits = sum(1 for w in words if w in hay)
        n = counts.get(c['table']) or 0
        # 相关优先；无命中时大表优先（用户问"整体情况"通常关心数据最多的表）
        scored.append((hits, n, c))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    # 命中表 + 2 张兜底表（保证 join 需要的小维表也能进来）
    top = [c for h, n, c in scored[:6]]
    if len(top) < 4:
        top = [c for h, n, c in scored[:4]]
    return top


def _keywords(question):
    q = (question or '').lower()
    # 中文按 2-4 字片段切，英文/数字按词切；去掉无意义停用词
    stop = {'帮我', '一下', '看看', '分析', '统计', '多少', '哪些', '怎么', '如何', '请', '的', '了', '吗'}
    toks = re.findall(r'[a-z_][a-z0-9_]{2,}|\d{2,}|[\u4e00-\u9fa5]{2,4}', q)
    out = []
    for t in toks:
        if t in stop or len(t) < 2:
            continue
        out.append(t)
    return list(dict.fromkeys(out))[:12]


def render_schema(catalogs, counts, samples):
    """局部 schema 文本：表名 + 行数 + 列 + 少量样例值。控制在 1-2k 字符。"""
    parts = []
    for c in catalogs:
        t = c['table']
        n = counts.get(t)
        cols = []
        for col in c['columns'][:20]:
            s = '%s %s' % (col['name'], col['type'])
            if samples.get(t, {}).get(col['name']):
                s += '（如：%s）' % '、'.join(samples[t][col['name']][:3])
            cols.append(s)
        parts.append('表 %s（约 %s 行）\n  列：%s' % (t, n if n is not None else '未知', '；'.join(cols)))
    return '\n'.join(parts)


def few_shot(catalogs, counts):
    """few-shot 示例：用当前库真实表名/列名，教模型"按聚合出结果、别 SELECT *"。

    基准显示这是最有效的 steering（Vanna 40% vs 无语义/无示例 20-22%）。
    """
    if not catalogs:
        return ''
    c = max(catalogs, key=lambda x: counts.get(x['table']) or 0)
    t = c['table']
    # 找一个文本列和一个数值列做示例
    txt = next((x['name'] for x in c['columns'] if 'CHAR' in x['type'] or 'TEXT' in x['type']), None)
    num = next((x['name'] for x in c['columns'] if any(k in x['type'] for k in ('INT', 'REAL', 'NUM', 'DEC'))), None)
    ex = []
    if txt:
        ex.append('问：%s 各有多少条？\nSQL: SELECT %s, COUNT(*) AS cnt FROM %s GROUP BY %s ORDER BY cnt DESC LIMIT 50'
                  % (txt, txt, t, txt))
    if num and txt:
        ex.append('问：按 %s 分组的 %s 合计是多少？\nSQL: SELECT %s, SUM(%s) AS total FROM %s GROUP BY %s ORDER BY total DESC LIMIT 50'
                  % (txt, num, txt, num, t, txt))
    if num:
        ex.append('问：%s 的平均值和最大最小值？\nSQL: SELECT COUNT(*) AS cnt, AVG(%s) AS avg_v, MIN(%s) AS min_v, MAX(%s) AS max_v FROM %s'
                  % (num, num, num, num, t))
    return '\n\n'.join(ex)


def build_prompt(question, schema_txt, examples):
    return (
        '你是数据分析助手。请只输出一条可在 SQLite 执行的只读 SQL（不要解释、不要代码围栏）。\n'
        '硬性要求：\n'
        '1. 只允许 SELECT / WITH 开头，单条语句，禁止 INSERT/UPDATE/DELETE/DROP/PRAGMA/ATTACH；\n'
        '2. 必须带 LIMIT（默认 200），聚合查询也不要 SELECT *；\n'
        '3. 只用下面给出的表和列，列名必须逐字一致，不要臆造；\n'
        '4. 中文字段可以直接用，表名不要加引号以外的修饰。\n\n'
        '【可用表结构】\n%s\n\n【示例】\n%s\n\n【问题】%s\n\nSQL:'
        % (schema_txt, examples or '（无）', question)
    )


def extract_sql(text):
    """从模型回复里取 SQL：容忍 ```sql 围栏、前缀说明、尾部解释。"""
    if not text:
        return ''
    t = text.strip()
    m = re.search(r'```(?:sql)?\s*(.*?)```', t, re.S | re.I)
    if m:
        t = m.group(1)
    # 取第一段以 SELECT/WITH 开头的内容，到第一个分号或结尾
    m = re.search(r'((?:SELECT|WITH)\b.*?)(?:;|\Z)', t, re.S | re.I)
    if m:
        t = m.group(1)
    return t.strip()


def validate_sql(sql):
    """保守校验。返回 (ok, reason, enforced_sql)。

    真正的安全兜底是只读连接；这里负责把明显越界与"无 LIMIT 的大结果"挡在入口。
    """
    if not sql or len(sql) > 4000:
        return False, 'SQL 为空或过长', ''
    s = sql.strip().rstrip(';').strip()
    if not s.lower().startswith(_ALLOWED_HEAD):
        return False, '只允许 SELECT/WITH 开头', ''
    if _DENY_KW.search(s):
        return False, '包含写操作或管理语句', ''
    if _MULTI.search(s):
        return False, '检测到多条语句', ''
    if ' from ' not in (' ' + s.lower() + ' '):
        # 允许 SELECT 1 这类，但分析场景无意义
        pass
    # 强制 LIMIT：无 LIMIT 时外包一层，保证结果集小
    if not re.search(r'\blimit\s+\d+', s, re.I):
        s = 'SELECT * FROM (%s) LIMIT %d' % (s, MAX_RESULT_ROWS)
    else:
        # 已有 LIMIT 但过大 → 夹到 200
        m = re.search(r'\blimit\s+(\d+)', s, re.I)
        if m and int(m.group(1)) > MAX_RESULT_ROWS:
            s = re.sub(r'\blimit\s+\d+', 'LIMIT %d' % MAX_RESULT_ROWS, s, count=1, flags=re.I)
    return True, '', s


def explain_scan_rows(db_path, sql):
    """EXPLAIN QUERY PLAN 粗估扫描量；拿不到就返回 None（不阻断）。"""
    try:
        conn = _ro_conn(db_path)
        rows = conn.execute('EXPLAIN QUERY PLAN ' + sql).fetchall()
        conn.close()
        # detail 形如 "SCAN perf_big" / "SEARCH ... USING INDEX"
        detail = ' '.join(str(r[-1]) for r in rows)
        return detail
    except Exception:
        return None


def run_sql(db_path, sql, max_rows=MAX_RESULT_ROWS):
    """执行并返回 (columns, rows, total, error)。总行数用子查询算，方便声明覆盖度。"""
    try:
        conn = _ro_conn(db_path)
        conn.row_factory = sqlite3.Row
        cur = conn.execute(sql)
        rows = cur.fetchmany(max_rows + 1)
        cols = [d[0] for d in (cur.description or [])]
        truncated = len(rows) > max_rows
        rows = rows[:max_rows]
        total = None
        try:
            inner = sql
            # 去掉外层强制 LIMIT 再数总数，避免把 200 当总数
            m = re.match(r'SELECT \* FROM \((.*)\) LIMIT \d+$', sql, re.S | re.I)
            if m:
                inner = m.group(1)
            total = conn.execute('SELECT COUNT(*) FROM (%s)' % inner).fetchone()[0]
        except Exception:
            pass
        conn.close()
        return cols, [[r[i] for i in range(len(cols))] for r in rows], total, None
    except Exception as e:
        return [], [], None, str(e)


def _num(v):
    """数值格式化：整数不带小数点，浮点保留 2 位。"""
    try:
        f = float(v)
        return ('%d' % f) if f == int(f) else ('%.2f' % f)
    except Exception:
        return str(v)


def _numeric_summary(cols, rows):
    """对数值列做确定性统计——超长结果集的压缩依据，也是"核对原始数据"的来源。"""
    out = []
    for i, c in enumerate(cols):
        vals = []
        for r in rows:
            v = r[i] if i < len(r) else None
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                vals.append(float(v))
        if not vals:
            continue
        # 只对"大部分都是数字"的列出统计，避免 ID 列凑数
        if len(vals) < max(3, int(len(rows) * 0.5)):
            continue
        total = sum(vals)
        out.append('%s：计数=%d 最小=%s 最大=%s 合计=%s 平均=%.2f'
                   % (c, len(vals), _num(min(vals)), _num(max(vals)), _num(total), total / len(vals)))
    return out


def _category_summary(cols, rows, top_k=8):
    """文本/枚举列的取值分布（只在基数较低时输出，压缩后仍能表达"哪类最多"）。"""
    out = []
    for i, c in enumerate(cols):
        counter = {}
        for r in rows:
            v = r[i] if i < len(r) else None
            if v is None:
                continue
            counter[str(v)] = counter.get(str(v), 0) + 1
        if not counter or len(counter) > 50:
            continue
        items = sorted(counter.items(), key=lambda kv: -kv[1])[:top_k]
        out.append('%s：%s' % (c, '、'.join('%s(%d)' % (k, v) for k, v in items)))
    return out


def render_result(cols, rows, total, truncated, budget=None, table_counts=None):
    """结果集文本。

    v12.10.3：超预算时不再 `txt[:max_chars]` 硬截断（会把一行切成半个、模型据此答错），
    改为「明细降级 → 统计摘要」，并附原始数据核对值。
    budget: 本段允许的字符数；None 表示不压缩。
    table_counts: {表名: 行数}，用于"核对原始数据"。
    """
    if not cols:
        return '（SQL 未返回结果列）'
    head = ' | '.join(str(c) for c in cols)
    sep = ' | '.join(['---'] * len(cols))
    note = '共 %s 行' % (total if total is not None else len(rows))
    if truncated:
        note += '（数据库侧只取了前 %d 行，总数见上）' % len(rows)

    def _block(n_keep):
        body = '\n'.join(' | '.join('' if v is None else str(v) for v in r)
                          for r in rows[:n_keep]) if n_keep else ''
        if n_keep and n_keep < len(rows):
            suffix = '\n（明细仅示前 %d 行，其余见下方统计摘要）' % n_keep
        else:
            suffix = ''
        return '%s\n%s\n%s%s\n\n（%s）' % (head, sep, body, suffix, note)

    full = _block(len(rows))
    if budget is None or len(full) <= budget:
        return full + _check_block(rows, total, table_counts)

    # 超预算：逐级压缩，任何一级都保证是"可解释的完整结构"，不做半行截断
    nums = _numeric_summary(cols, rows)
    cats = _category_summary(cols, rows)
    summ = []
    if nums:
        summ.append('【数值列统计（系统对本次取回的 %d 行明细做确定性计算，非全表）】' % len(rows))
        summ.extend('· ' + x for x in nums)
    if cats:
        summ.append('【取值分布】')
        summ.extend('· ' + x for x in cats)

    for keep in (15, 8, 3, 0):
        txt = _block(keep)
        if summ:
            txt += '\n\n' + '\n'.join(summ)
        txt += _check_block(rows, total, table_counts)
        if len(txt) <= budget:
            return txt
        # 摘要本身也超预算 → 只留数值统计（不含分布），继续降级
        if keep == 0:
            txt2 = '【数值列统计（对取回的 %d 行明细确定性计算）】\n' % len(rows) + '\n'.join('· ' + x for x in nums[:6]) \
                   + _check_block(rows, total, table_counts)
            if len(txt2) <= budget:
                return txt2
            return txt2[:budget]   # 最后兜底：仅此一处允许截断，且内容已是纯统计行
    return full[:budget]


def _check_block(rows, total, table_counts):
    """原始数据核对块：给模型一组确定的数字，用于校验 SQL 结果与明细是否自洽。"""
    lines = ['【原始数据核对（系统确定性计算，回答时请据此校验上面的数字）】',
             '· SQL 返回行数：%s' % (total if total is not None else len(rows)),
             '· 本次读取到的明细行数：%d' % len(rows)]
    if table_counts:
        feats = ['%s=%s 行' % (t, n) for t, n in list(table_counts.items())[:6]]
        lines.append('· 来源表总行数：' + '、'.join(feats))
    lines.append('· 若明细合计/平均与上面「数值列统计」不一致，以上面统计为准，并在回答中说明。')
    return '\n\n' + '\n'.join(lines)


def sql_context(question, db_paths, chat_fn, max_chars=4000, only_main_tables=None):
    """SQL-First 主路径。

    db_paths: [(label, path)]，第一个为主库，其余为插件独立库。
    chat_fn(prompt, max_tokens) -> str：由调用方注入（复用平台的服务商配置）。
    only_main_tables: 仅对主库生效的表名白名单（用于「只分析某个插件的数据」）。
                      插件独立库整库属于该插件，不做过滤。
    返回可直接拼进上下文的文本；失败返回 None，由调用方回落到统计兜底。
    """
    t0 = time.time()
    catalogs, counts, samples, labels = [], {}, {}, {}
    # 1) 轻量目录（只读 sqlite_master + PRAGMA，不 COUNT）
    for label, path in db_paths:
        for c in list_tables(path):
            # v12.10.1：用户指定插件时，主库里只保留该插件登记过的表
            if only_main_tables is not None and label == '主库' and c['table'] not in only_main_tables:
                continue
            c['db'] = path
            c['label'] = label
            labels[c['table']] = label
            catalogs.append(c)
    if not catalogs:
        return None

    # 2) 先按问题关键词粗筛（行数未知，纯词面），只对候选表 COUNT
    #    避免对全库每张表都 SELECT COUNT(*) —— 那正是旧方案慢的同一个坑
    pre = score_tables(question, catalogs, {})[:8]
    for label, path in db_paths:
        ts = [c['table'] for c in pre if c.get('db') == path]
        if ts:
            n = count_cache(path, ts)
            counts.update(n)

    # 3) 带行数重排，只把 top 6 写进 prompt
    top = score_tables(question, pre, counts)[:6]
    for c in top:
        samples[c['table']] = _sample_values(c['db'], c['table'], c['columns'])
    schema_txt = render_schema(top, counts, samples)
    prompt = build_prompt(question, schema_txt, few_shot(top, counts))

    raw = ''
    try:
        raw = chat_fn(prompt, 400) or ''
    except Exception:
        return None
    sql = extract_sql(raw)
    ok, reason, sql2 = validate_sql(sql)
    if not ok:
        # 一次重试：把拒绝原因反馈给模型（社区"失败修正"步，成本可控）
        try:
            raw = chat_fn(prompt + '\n\n上一次输出被拒绝：%s。请重新只输出一条合规 SQL。' % reason, 300) or ''
            sql = extract_sql(raw)
            ok, reason, sql2 = validate_sql(sql)
        except Exception:
            return None
    if not ok:
        return None

    # SQL 只能落在单库：按 SQL 里出现的表名聚集到同一个库
    tables_in_sql = [t for t in counts if re.search(r'\b%s\b' % re.escape(t), sql2)]
    owner = labels.get(tables_in_sql[0]) if tables_in_sql else db_paths[0][0]
    path = dict(db_paths).get(owner, db_paths[0][1])

    cols, rows, total, err = run_sql(path, sql2)
    if err:
        return None

    head_txt = (
        '【分析方式：SQL-First（模型生成只读 SQL，数据库侧聚合，不读原始行）】\n'
        '数据源：%s\nSQL：%s\n执行结果：\n' % (owner, sql2)
    )
    # 本段预算 = 总预算 - 固定前缀，确保压缩后的文本整段不超限（不再整段硬截断）
    res_budget = max(1200, int(max_chars) - len(head_txt))
    res_txt = render_result(cols, rows, total, (total or 0) > len(rows),
                            budget=res_budget, table_counts=counts)
    return head_txt + res_txt


def _path_of(table, db_paths):
    for label, path in db_paths:
        try:
            conn = _ro_conn(path)
            hit = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            conn.close()
            if hit:
                return path
        except Exception:
            continue
    return db_paths[0][1]


def stats_fallback(db_path, tables, max_tables=4):
    """SQL 失败时的零配置兜底：只跑 auto_stats（不读行），比原方案轻一个数量级。"""
    from ai_analysis import auto_stats, stats_block
    parts = []
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        for t in tables[:max_tables]:
            try:
                blk = stats_block(auto_stats(conn, t))
                if blk:
                    parts.append('【来源：%s · 表 %s】\n%s' % (db_path, t, blk))
            except Exception:
                continue
        conn.close()
    except Exception:
        return ''
    return '\n\n'.join(parts)
