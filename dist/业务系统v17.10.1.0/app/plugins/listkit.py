# -*- coding: utf-8 -*-
"""全站列表的搜索 / 筛选 / 分页公共件（v17.9.37.0）。

放在 plugins/ 下而不是 app/ 根目录，是为了让「插件包快照」把这件工具一起带走：
插件包还原只写 plugins/ 下的文件，放根目录的模块不会被别处带走，
将来用「只还原插件包」这条路恢复时插件代码会 import 不到。

口径（与用例执行页一致）：
  1. 条件进 SQL 的 WHERE；
  2. 总数单独 COUNT(*)；
  3. 候选下拉取全库字典；
  4. LIMIT/OFFSET 只决定先看哪一屏。
"""
import re

_ESCAPE = '\\'


def esc_like(value):
    """把用户输入转义成 LIKE 字面量：% 和 _ 不再是通配符。配合 ESCAPE '\\' 使用。

    不转义时，输入一个 % 会变成 LIKE '%%%'，等于把全表返回，看起来像「筛选没生效」。
    """
    text = (value or '').strip()
    if not text:
        return ''
    return (text.replace(_ESCAPE, _ESCAPE + _ESCAPE)
                .replace('%', _ESCAPE + '%')
                .replace('_', _ESCAPE + '_'))


def like_arg(value):
    """含首尾 % 的 LIKE 参数；空输入返回空串，调用方据此跳过该条件。"""
    text = esc_like(value)
    return ('%' + text + '%') if text else ''


def like_any(keyword, columns, escape=True):
    """生成 (条件 SQL, 参数列表)：任一列 LIKE 命中。

    columns 传列名列表，例如 ['o.no', 'o.title']。
    返回 ('(o.no LIKE ? ESCAPE \'\\\' OR ...)', [ '%kw%', '%kw%' ])；关键词为空返回 ('', [])。
    """
    arg = like_arg(keyword) if escape else ('%' + (keyword or '').strip() + '%')
    if not arg:
        return '', []
    clause = ' OR '.join(['%s LIKE ?%s' % (c, " ESCAPE '\\'" if escape else '') for c in columns])
    return '(' + clause + ')', [arg] * len(columns)


def parse_int(value, default=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def parse_page(args, size=20, max_size=200, size_key='size', page_key='page'):
    """解析页码与每页条数。非法值回落 1，负数归 1，超上限截断。"""
    page = parse_int(args.get(page_key), 1)
    if page < 1:
        page = 1
    try:
        per = int(args.get(size_key) or size)
    except (TypeError, ValueError):
        per = size
    per = max(1, min(per, max_size))
    return page, per


def page_window(total, page, per):
    """把总行数收敛成 (page, pages, offset)。页数越界自动收到最后一页，避免空表。"""
    total = max(0, int(total or 0))
    per = max(1, int(per or 1))
    pages = max(1, (total + per - 1) // per)
    page = min(max(1, int(page or 1)), pages)
    return page, pages, (page - 1) * per


_ROOM = re.compile(r'[?&](page|p)=[^&]*')


def pager_qs(query_string, drop=('page', 'p')):
    """翻页链接要保留的 query string：去掉页码，其余筛选条件原样带上。

    传 request.query_string 的解码结果或原始串都行。
    """
    raw = query_string or ''
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode('utf-8', 'ignore')
    raw = raw.strip().lstrip('?')
    if not raw:
        return ''
    kept = []
    for part in raw.split('&'):
        if not part:
            continue
        key = part.split('=', 1)[0]
        if key in drop:
            continue
        kept.append(part)
    return '&'.join(kept)


def count_rows(con, table, where='', args=(), alias=''):
    """统一计数入口：总数必须来自 COUNT(*)，不能用本页行数冒充。"""
    sql = 'SELECT COUNT(*) FROM %s%s' % (table, (' ' + alias) if alias else '')
    if where:
        sql += ' WHERE ' + where
    row = con.execute(sql, tuple(args)).fetchone()
    if row is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError, IndexError):
        return int(row['c'] or 0)
