# -*- coding: utf-8 -*-
"""缺陷状态可达性巡检（v17.11.0.1）

死路不是靠用户踩出来才发现：状态矩阵里每个状态，至少要有一个人能做的一个动作；
下拉里出现的每个目标状态，都要有对应动作；动作要的字段，页面上必须有对应控件。

巡检三件事：
  1. 每个状态都能走到「已关闭」（处理人/验证人任一路径）；
  2. 每个状态下拉选项都能落到动作，且动作需要的字段在模板里有 data-need 控件；
  3. 老的「待定位」这类历史状态也仍可达，不会被迁移漏掉。

退出码 1 = 有死路，直接挂进回归清单。
用法： python3 app/tools/audit_reachability.py --app <含 app/ 的目录>
"""
import argparse
import os
import re
import sys

NEED_BY_TEMPLATE = [
    'plugins/dept_testing/templates/qt_lean_defect_page.html',
    'plugins/dept_testing/templates/_qt_defect_detail.html',
]

# 这些 needs 由页面固定控件满足，不需要 data-need
IMPLICIT_FIELDS = {'assignee': '转派弹窗的下拉', 'note': '处理区常驻输入框'}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--app', required=True, help='应用目录（含 plugins/）')
    args = ap.parse_args()
    root = os.path.abspath(args.app)

    sys.path.insert(0, root)
    from plugins.dept_testing import qt_db as D  # noqa: E402
    from plugins.dept_testing import qt_lean as Q  # noqa: E402

    problems = []

    def need_ok(name):
        if name in IMPLICIT_FIELDS:
            return True
        for rel in NEED_BY_TEMPLATE:
            p = os.path.join(root, rel)
            if not os.path.exists(p):
                continue
            html = open(p, encoding='utf-8').read()
            if re.search(r'data-need="%s"' % re.escape(name), html):
                return True
        return False

    print('状态矩阵巡检')
    for st in D.DEFECT_STATUS + ['待定位']:
        nxt = D.DEFECT_NEXT.get(st) or []
        acts = []
        for target in nxt:
            action = D.DEFECT_STATUS_ACTION.get((st, target))
            if not action:
                problems.append('%s → %s 没有动作，下拉点了会没反应' % (st, target))
                continue
            acts.append((target, action))
        if not nxt:
            problems.append('%s 没有任何出口' % st)
        if st != '已关闭' and not any(t == '已关闭' for t, _ in acts):
            problems.append('%s 走不到「已关闭」，这条缺陷会卡死在半路' % st)
        print('  %-5s 出口 %-22s 动作 %s' % (st, '、'.join(nxt) or '—', '、'.join(a for _, a in acts) or '—'))

    print('\n动作字段巡检')
    for action, needs in Q.DEFECT_ACTION_NEEDS.items():
        if action != 'comment' and action not in Q.DEFECT_ACTION_TARGET:
            problems.append('动作 %s 没有目标状态' % action)
        if action not in Q.DEFECT_ACTION_TITLE:
            problems.append('动作 %s 没有界面名称' % action)
        bad = [n for n in needs if not need_ok(n)]
        if bad:
            problems.append('动作 %s 需要 %s，但页面上没有对应控件（点了只能报错）'
                            % (action, '、'.join(bad)))
        print('  %-11s 需要 %-28s %s' % (action, '、'.join(needs) or '—', 'OK' if not bad else '缺 ' + ','.join(bad)))

    # 关闭的两条真实路径：有解决记录走验证通过；没有解决记录必须能选结论
    has_res_needs = Q.DEFECT_ACTION_NEEDS.get('close', [])
    if 'note' not in has_res_needs:
        problems.append('close 少了 note 必填')
    close_codes = list(D.DEFECT_CLOSE_CODES)
    if not close_codes:
        problems.append('DEFECT_CLOSE_NONFIX 为空：没有解决记录的缺陷无法收尾')
    print('\n关闭路径：有解决记录 → 验证通过；无解决记录 → 已修复（也记验证通过）或六类非修复结论（%s）'
          % '、'.join(close_codes))

    if problems:
        print('\n发现死路：')
        for x in problems:
            print('  - ' + x)
        return 1
    print('\n没有死路。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
