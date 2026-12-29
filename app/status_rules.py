"""全站状态口径唯一出口（v17.11.4.0）

为什么单独一个文件：同一个“算不算关闭 / 算不算完成”的判断，以前散在
qt_db、qt_lean、version_chain、file_center 和 4 个模板里，各自写一份字符串比较，
于是同一件事在不同页面会出现两个数（总览把“待验证”算未关闭、缺陷台账不算）。

这里只放判定和展示映射，业务模块一律调用，不再在别处手写状态字符串。

口径（2026-12-29 与负责人确认）：
- 缺陷：只有「已关闭」算关闭；「已解决」在界面显示为「待验证」，仍算未关闭。
- WBS：只有「已完成」算完成；「已取消」算已结束，不进完成率分母。
- 需求：只有「已关闭」算关闭。
"""

try:  # 以应用包方式启动
    from enums import DEFECT_STATUS_LABEL
except ImportError:  # 兼容直接运行
    from app.enums import DEFECT_STATUS_LABEL

# ---------------------------------------------------------------- 缺陷

DEFECT_CLOSED = ('已关闭',)
# 仍在流转中的缺陷（含待验证）；用于所有“未关闭缺陷”计数与列表
DEFECT_OPEN_EXCLUDED = DEFECT_CLOSED


def _norm(status):
    return (status or '').strip()


def defect_closed(status):
    return _norm(status) in DEFECT_CLOSED


def defect_open(status):
    """未关闭：除「已关闭」以外都算，包括界面上的「待验证」。"""
    return not defect_closed(status)


def defect_open_where(col='status'):
    """SQL 片段：未关闭缺陷。col 只传列名，不传值，避免拼串。"""
    return "COALESCE(%s,'')<>'已关闭'" % col


def defect_label(status):
    """内部码 → 界面文案（已解决 → 待验证）。"""
    v = _norm(status)
    return DEFECT_STATUS_LABEL.get(v, v) or '—'


def defect_badge(status):
    """状态徽章：全站统一配色，模板只调用这个函数。

    返回 {'cls': css 类名, 'label': 界面文案, 'closed': 是否已关闭}
    """
    v = _norm(status)
    if v in ('待定位', '待修复'):
        cls = 's-todo'
    elif v == '修复中':
        cls = 's-fixing'
    elif v == '已解决':
        cls = 's-verify'
    elif v == '已关闭':
        cls = 's-closed'
    elif v == '挂起':
        cls = 's-hold'
    else:
        cls = 's-reopen'
    return {'cls': cls, 'label': defect_label(v), 'closed': defect_closed(v)}


# ---------------------------------------------------------------- WBS

WBS_DONE = ('已完成',)
WBS_CANCELLED = ('已取消',)


def wbs_cancelled(status):
    return _norm(status) in WBS_CANCELLED


def wbs_done(status, progress=None):
    """完成：已完成，或进度记到 100；已取消不算完成。"""
    if wbs_cancelled(status):
        return False
    if _norm(status) in WBS_DONE:
        return True
    try:
        return int(float(progress or 0)) >= 100
    except (TypeError, ValueError):
        return False


def wbs_countable(status):
    """进不进完成率分母：已取消的任务剔除，其余都算。"""
    return not wbs_cancelled(status)


# ---------------------------------------------------------------- 需求

DEMAND_CLOSED = ('已关闭', '关闭')


def demand_closed(status):
    return _norm(status) in DEMAND_CLOSED


# ---------------------------------------------------------------- 收尾门禁
# 以前「完成本轮测试」和「标记发布」在模板、路由、版本页各写一套 if，
# 判断条件一旦有一处被改动就对不上。现在两处门禁都只读这两个函数。
def round_gate(case_total, notrun):
    """本轮能不能收尾：用例都执行完。返回 (ok, 原因)。"""
    total, left = int(case_total or 0), int(notrun or 0)
    if total <= 0:
        return False, '这一轮还没有用例，先定范围'
    if left > 0:
        return False, '还有 %d 条用例未执行' % left
    return True, ''


def release_gate(case_total, notrun, report_count):
    """能不能把这一轮标记为发布版本：用例执行完 + 有测试报告。返回 (ok, 原因)。"""
    ok, why = round_gate(case_total, notrun)
    if not ok:
        return False, why
    if int(report_count or 0) <= 0:
        return False, '还没有生成测试报告'
    return True, ''
