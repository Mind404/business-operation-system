#!/usr/bin/env python3
"""保存入口巡检（v17.11.1.0）

背景：全站保存状态统一到 static/js/save-state.js 的 BosSave 之后，
新页面最容易犯的错还是“自己写了一个 fetch 保存、成功了却不告诉守卫”，
于是又回到“明明已保存还弹未保存”。这个脚本把这类漏接点扫出来，
和 audit_reachability.py 一样作为打包前的固定检查。

判定：在模板/JS 里每一处 `fetch(... method: 'POST' ...)`，向后 1200 字符内
必须出现 BosSave.markSaved / markSaved / markError / dsMarkSaved 之一；
否则列为“未接保存状态”，需要接入或加入 WHITELIST。

用法：
    python3 app/tools/audit_save_paths.py --app .
    python3 app/tools/audit_save_paths.py --app . --strict   # 有未接点则退出码 1
"""
import argparse
import os
import re
import sys

# 只做上传/动作、不承载“字段保存”的文件：命中也不算漏接，但仍会打印，便于人工复核
WHITELIST = {
    'tools/demand_migrate/ui.html',        # 独立的旧版迁移小工具，不加载 base.html 守卫
    'static/paste-image.js',               # 贴图上传，保存由正文表单负责
    'plugins/univer_sheet/templates/univer_index.html',
    'plugins/univer_sheet/templates/univer_room.html',
    'templates/base.html',                 # 全站基础脚本（草稿/心跳），页面级保存不在这里
    'templates/index.html',
    'templates/admin_ai.html',             # 管理页动作，保存后整页刷新
    'templates/admin_email.html',
    # 大页面以“动作型”写请求为主（导入/审批/上传/删除/备注刷新），保存后整块重绘或跳转；
    # 其中会留在页面上的字段即存（状态/进度）已单独接 BosSave.markSaved。
    'plugins/wbs/templates/wbs_project_detail.html',
}

POST_RE = re.compile(r"fetch\s*\(", re.S)
METHOD_RE = re.compile(r"method\s*:\s*['\"]POST['\"]", re.I)
MARK_RE = re.compile(r"BosSave\.markSaved|BosSave\.markError|\bmarkSaved\s*\(|dsMarkSaved")
ACTION_RE = re.compile(r"bos-save:\s*action")
WINDOW = 1200


def iter_files(root):
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ('.git', 'node_modules', 'dist', 'build_out', 'data', '__pycache__')]
        if '/univer/' in base.replace('\\', '/'):
            continue
        for f in files:
            if f.endswith(('.html', '.js')):
                yield os.path.join(base, f)


def scan_file(path):
    try:
        text = open(path, encoding='utf-8', errors='ignore').read()
    except OSError:
        return []
    hits = []
    for m in POST_RE.finditer(text):
        # 从 fetch( 起找 400 字符内的 method: 'POST'
        head = text[m.start():m.start() + 400]
        if not METHOD_RE.search(head):
            continue
        scope = text[max(0, m.start() - 300):m.start() + WINDOW]
        if MARK_RE.search(scope) or ACTION_RE.search(scope):
            continue
        line = text.count('\n', 0, m.start()) + 1
        fn = ''
        fmm = re.search(r"function\s+([A-Za-z_$][\w$]*)\s*\(", text[max(0, m.start() - 800):m.start()])
        if fmm:
            fn = fmm.group(1)
        hits.append((line, fn))
    return hits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--app', default='.')
    ap.add_argument('--strict', action='store_true')
    args = ap.parse_args()
    app = args.app
    if not os.path.isdir(app):
        print('目录不存在：%s' % app)
        return 2
    unmarked = []
    whitelisted = 0
    total = 0
    for path in sorted(iter_files(app)):
        rel = os.path.relpath(path, app).replace('\\', '/')
        hits = scan_file(path)
        if not hits:
            continue
        total += len(hits)
        if rel in WHITELIST:
            whitelisted += len(hits)
            continue
        for line, fn in hits:
            unmarked.append((rel, line, fn))
    print('扫描到 POST 写请求 %d 处，其中白名单（上传/动作/独立工具）%d 处。' % (total, whitelisted))
    if not unmarked:
        print('没有未接保存状态的写请求。')
        return 0
    print('\n以下位置保存后没有回写基线或标记失败，需接入 BosSave 或说明为何不需要：')
    for rel, line, fn in unmarked:
        print('  %-58s 第 %-5d 行 %s' % (rel, line, ('（%s）' % fn) if fn else ''))
    return 1 if args.strict else 0


if __name__ == '__main__':
    sys.exit(main())
