# -*- coding: utf-8 -*-
"""纯 SVG 图表：不引入前端图表库，保证便携版离线可用。"""
import math

from markupsafe import Markup, escape

PALETTE = ['#0f9d58', '#dc2626', '#f59e0b', '#2f6bff', '#7c3aed', '#0ea5e9', '#84cc16', '#64748b']


def donut(pairs, size=168, thickness=22, center_label='', center_sub=''):
    """pairs: [(label, value, color)] → 环形图 + 图例。"""
    pairs = [(l, v, c) for l, v, c in pairs]
    total = sum(v for _, v, _ in pairs) or 1
    r = (size - thickness) / 2
    cx = cy = size / 2
    circ = 2 * math.pi * r
    offset = 0.0
    arcs = []
    for label, value, color in pairs:
        label = escape(str(label))
        frac = value / total
        dash = circ * frac
        arcs.append(
            '<circle cx="%.1f" cy="%.1f" r="%.1f" fill="none" stroke="%s" stroke-width="%d" '
            'stroke-dasharray="%.2f %.2f" stroke-dashoffset="%.2f" transform="rotate(-90 %.1f %.1f)">'
            '<title>%s: %d</title></circle>'
            % (cx, cy, r, color, thickness, max(dash - 1.2, 0), circ - max(dash - 1.2, 0),
               -offset, cx, cy, label, value))
        offset += dash
    legend = ''.join(
        '<li><i style="background:%s"></i><span>%s</span><b>%d</b></li>' % (c, escape(str(l)), v)
        for l, v, c in pairs)
    html = (
        '<div class="qt-donut"><svg viewBox="0 0 %d %d" width="%d" height="%d" role="img">'
        '<circle cx="%.1f" cy="%.1f" r="%.1f" fill="none" stroke="#eef2f8" stroke-width="%d"></circle>%s'
        '<text x="%.1f" y="%.1f" text-anchor="middle" class="qt-donut-num">%s</text>'
        '<text x="%.1f" y="%.1f" text-anchor="middle" class="qt-donut-sub">%s</text></svg>'
        '<ul class="qt-legend">%s</ul></div>'
        % (size, size, size, size, cx, cy, r, thickness, ''.join(arcs),
           cx, cy - 2, escape(str(center_label)), cx, cy + 18, escape(str(center_sub)), legend))
    return Markup(html)


def bars(rows, max_value=None, color_fn=None, unit=''):
    """rows: [(label, value, sub)] → 横向条形图。"""
    if not rows:
        return Markup('<div class="qt-empty">暂无数据</div>')
    mx = max_value or max([v for _, v, _ in rows] + [1])
    out = ['<div class="qt-bars">']
    for i, (label, value, sub) in enumerate(rows):
        raw_label, raw_sub = str(label), str(sub)
        label, sub = escape(raw_label), escape(raw_sub)
        color = color_fn(value, i) if color_fn else PALETTE[i % len(PALETTE)]
        pct = max(min(value * 100.0 / mx, 100), 0.8) if value else 0
        out.append(
            '<div class="qt-bar-row"><span class="qt-bar-label" title="%s">%s</span>'
            '<span class="qt-bar-track"><i style="width:%.1f%%;background:%s"></i></span>'
            '<b class="qt-bar-value">%s%s</b>%s</div>'
            % (label, label, pct, color, value, unit,
               ('<em class="qt-bar-sub">%s</em>' % sub) if raw_sub else ''))
    out.append('</div>')
    return Markup(''.join(out))


def stacked(parts, height=14):
    """parts: [(label, value, color)] → 单条堆叠进度。"""
    total = sum(v for _, v, _ in parts) or 1
    segs = ''.join('<i style="width:%.2f%%;background:%s" title="%s %d"></i>' % (v * 100.0 / total, c, escape(str(l)), v)
                   for l, v, c in parts if v)
    return Markup('<div class="qt-stack" style="height:%dpx">%s</div>' % (height, segs or '<i style="width:100%;background:#eef2f8"></i>'))
