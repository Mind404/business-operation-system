# -*- coding: utf-8 -*-
"""时间格式的唯一出口（v17.11.2.0）

历史问题：10 种 strftime 格式散落在各插件，库里写秒、界面显示分、导出又一种，
同一个时间在不同页面写法不一致；每个模块还各抄了一份 _now()。

约定：
  * 落库统一用 TS（秒级，'YYYY-MM-DD HH:MM:SS'）；
  * 界面统一用 SHORT（'YYYY-MM-DD HH:MM'），只有需要秒的日志类场景用 TS；
  * 新代码不要再写 strftime，从这里取。
"""
from datetime import datetime

TS = '%Y-%m-%d %H:%M:%S'      # 落库/日志
SHORT = '%Y-%m-%d %H:%M'      # 界面展示
DAY = '%Y-%m-%d'              # 只到日
MONTH = '%Y-%m'               # 只到月
COMPACT = '%Y%m%d'            # 编号片段


def now_str():
    return datetime.now().strftime(TS)


def today_str():
    return datetime.now().strftime(DAY)


def month_str():
    return datetime.now().strftime(MONTH)


def compact_str():
    return datetime.now().strftime(COMPACT)


def fmt(value, style=SHORT):
    """把库里的时间串/日期对象统一格式化成展示文案；空值返回 ''。"""
    if not value:
        return ''
    if isinstance(value, datetime):
        return value.strftime(style)
    text = str(value).strip()
    for src in (TS, SHORT, DAY, '%Y/%m/%d %H:%M:%S', '%Y/%m/%d %H:%M',
                '%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M'):
        try:
            return datetime.strptime(text, src).strftime(style)
        except ValueError:
            continue
    return text
