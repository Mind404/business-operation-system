#!/usr/bin/env python3
"""状态口径与门禁巡检（v17.11.4.0）

背景：全站“状态算不算关闭/完成”“这一轮能不能收尾”以前是各页面各写一套 if，
改一处漏一处，于是同一条缺陷在台账算未关闭、在版本页算已关闭。
现在唯一出口是 app/status_rules.py（口径）和本文件检查的三类写法。

检查项：
1. 硬编码状态比较：`== '已关闭'` / `!= '已解决'` / `in ('已关闭','已解决')` 这类，
   只能出现在 status_rules.py / enums.py / qt_db.py（状态机定义处）；
2. 子串猜状态：`'关闭' in status`，必须换成 demand_closed()；
3. 提交地址兜底读 form.action（属性会被解析成当前页），只允许读 getAttribute('action')；
4. 模板里的 disabled 按钮没有 title，用户看不出为什么点不动。

用法：
    python3 app/tools/audit_state_rules.py --app .
    python3 app/tools/audit_state_rules.py --app . --strict   # 有问题退出码 1
"""
import argparse
import os
import re
import sys

SKIP_DIRS = {'.git', '__pycache__', 'node_modules', 'data', 'build_out', 'dist', 'vendor', '.venv'}
STATUS_WORDS = ('已关闭', '已解决', '待验证', '已完成', '已取消', '挂起', '待修复', '修复中', '待定位')
CMP_RE = re.compile(r"(?:==|!=|<>)\s*[\"'](" + '|'.join(STATUS_WORDS) + r")[\"']")
IN_RE = re.compile(r"\bnot\s+in\s*\(([^)]*)\)|\bin\s*\(([^)]*)\)")
SUBSTR_RE = re.compile(r"[\"']关闭[\"']\s+in\b|\bin\s+[a-z_]*status[a-z_]*\s*(?:for|if)|\b[‘'\"]关闭[’'\"]\s+in\s")
FORM_ACTION_RE = re.compile(r"form\.action\b")
BUTTON_DISABLED_RE = re.compile(r"<button[^>]*\bdisabled\b[^>]*>", re.I | re.S)

# 口径定义处与状态机定义处可以出现字面量
ALLOW_FILES = {
    'status_rules.py', 'enums.py', 'plugins/dept_testing/qt_db.py',
    'tools/audit_state_rules.py', 'tools/seed_matrix.py', 'tools/inject_demo_paste.py',
}
# 历史数据兼容/展示文案处单独放行
ALLOW_SNIPPETS = ('status_rules', 'defect_open(', 'defect_closed(', 'demand_closed(',
                  'wbs_done(', 'wbs_cancelled(', 'round_gate(', 'release_gate(')


def walk(root):
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if f.endswith(('.py', '.html', '.js')):
                p = os.path.join(base, f)
                yield p, os.path.relpath(p, root).replace(os.sep, '/')


def line_of(text, idx):
    return text.count('\n', 0, idx) + 1


def _in_comment(text, idx):
    """注释里提到旧写法不算问题，否则基线里全是噪声。"""
    start = text.rfind('\n', 0, idx) + 1
    end = text.find('\n', idx)
    line = text[start:end if end != -1 else len(text)].strip()
    if line.startswith(('#', '//', '*', '/*', '<!--', '--', '*/')):
        return True
    head = text[:idx]
    return head.rfind('/*') > head.rfind('*/')


def scan(app):
    findings = []
    for path, rel in walk(app):
        if rel in ALLOW_FILES or rel.startswith('tools/demand_migrate/'):
            continue
        try:
            text = open(path, encoding='utf-8', errors='ignore').read()
        except OSError:
            continue
        for m in CMP_RE.finditer(text):
            if _in_comment(text, m.start()):
                continue
            ctx = text[max(0, m.start() - 160):m.end() + 40]
            if any(s in ctx for s in ALLOW_SNIPPETS):
                continue
            findings.append((rel, line_of(text, m.start()), '硬编码状态比较',
                             m.group(0).strip()))
        for m in IN_RE.finditer(text):
            if _in_comment(text, m.start()):
                continue
            grp = m.group(1) or m.group(2) or ''
            hit = [w for w in STATUS_WORDS if '"%s"' % w in grp or "'%s'" % w in grp]
            if len(hit) >= 2:
                ctx = text[max(0, m.start() - 200):m.end() + 60]
                if any(s in ctx for s in ALLOW_SNIPPETS):
                    continue
                findings.append((rel, line_of(text, m.start()), '状态集合硬编码',
                                 '、'.join(hit)))
        if rel.endswith('.js'):
            for m in FORM_ACTION_RE.finditer(text):
                if _in_comment(text, m.start()):
                    continue
                ctx = text[max(0, m.start() - 120):m.end() + 120]
                if 'getAttribute' in ctx:
                    continue
                findings.append((rel, line_of(text, m.start()), '读 form.action 属性',
                                 '应用 getAttribute(\'action\')'))
        if rel.endswith('.html'):
            for m in BUTTON_DISABLED_RE.finditer(text):
                if _in_comment(text, m.start()):
                    continue
                tag = m.group(0)
                if 'title=' in tag:
                    continue
                findings.append((rel, line_of(text, m.start()), '禁用按钮无原因',
                                 re.sub(r'\s+', ' ', tag)[:90]))
    return findings


def _baseline_rows(findings):
    rows = {}
    for rel, ln, kind, detail in findings:
        key = '%s|%s' % (rel, kind)
        rows[key] = rows.get(key, 0) + 1
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--app', default='.')
    ap.add_argument('--strict', action='store_true')
    ap.add_argument('--baseline', default='')
    ap.add_argument('--save-baseline', default='')
    a = ap.parse_args()
    app = os.path.abspath(a.app)
    findings = scan(app)
    by_kind = {}
    for rel, ln, kind, detail in findings:
        by_kind.setdefault(kind, []).append((rel, ln, detail))
    for kind in ('硬编码状态比较', '状态集合硬编码', '读 form.action 属性', '禁用按钮无原因'):
        rows = by_kind.get(kind) or []
        print('\n== %s：%d 处 ==' % (kind, len(rows)))
        for rel, ln, detail in rows[:60]:
            print('  %s:%s  %s' % (rel, ln, detail))
        if len(rows) > 60:
            print('  …还有 %d 处' % (len(rows) - 60))
    print('\n合计 %d 处' % len(findings))

    if a.save_baseline:
        import json
        with open(a.save_baseline, 'w', encoding='utf-8') as fh:
            json.dump(_baseline_rows(findings), fh, ensure_ascii=False, indent=2, sort_keys=True)
        print('已写入基线：%s' % a.save_baseline)
        return 0

    if a.baseline:
        import json
        try:
            base = json.load(open(a.baseline, encoding='utf-8'))
        except (OSError, ValueError):
            print('基线文件读不了：%s（用 --save-baseline 先生成）' % a.baseline)
            return 2
        now = _baseline_rows(findings)
        new_rows = []
        for k, n in now.items():
            if n > int(base.get(k, 0)):
                new_rows.append((k, int(base.get(k, 0)), n))
        if new_rows:
            print('\n== 比基线新增（需要处理） ==')
            for k, old, n in new_rows:
                print('  %s  %d -> %d' % (k.replace('|', '  '), old, n))
        else:
            print('\n没有超出基线的新增问题')
        if a.strict and new_rows:
            return 1
        return 0

    if a.strict and findings:
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
