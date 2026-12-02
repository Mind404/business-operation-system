# -*- coding: utf-8 -*-
"""需求工单状态契约（v16.4.0.0）

需求工单插件与版本规划插件都从这里取状态集合，避免版本规划再手抄一份。
只定义状态语义，不引入 Flask / 插件依赖，两个插件可以安全共用。
"""

STATUS_NEW = '待评审'
STATUS_CLOSED = '已关闭'

# 需求工单执行状态：一步都不多
STATUS_FLOW = [
    '待评审', '待优先级确认', '待方案锁定', '方案已锁定', '任务分解中', '开发中',
    '自测完成', '上库审查', '已构建', '冒烟通过', '待转测',
    '转测中', '待验收确认', '验收通过', '已入库', '已出库',
]

ACTIVE_STATUSES = STATUS_FLOW[:STATUS_FLOW.index('验收通过') + 1]
DONE_STATUSES = ['验收通过', '已入库', '已出库']
OPEN_STATUSES = STATUS_FLOW[:STATUS_FLOW.index('验收通过')]

# 方案锁定前的状态，统一留在需求池「待过滤」，不提前进入规划池。
PRE_PLAN_STATUSES = STATUS_FLOW[:STATUS_FLOW.index('方案已锁定')]

# 规划池 / 正常版本候选：方案已经锁定、正在任务分解，尚未进入开发。
# 「待方案锁定」还停留在方案上游，归需求池「待过滤」，不提前放进候选。
PLANNING_READY_STATUSES = ['方案已锁定', '任务分解中']
NORMAL_PLANNABLE_STATUSES = list(PLANNING_READY_STATUSES)

# 补排期风险候选：已经进入开发甚至已验收，但仍没有版本号。
# 历史脏数据允许纳入，但页面必须标风险，提交时必须显式确认。
RISK_PLANNABLE_STATUSES = STATUS_FLOW[STATUS_FLOW.index('开发中'):]

# 兼容旧口径：版本侧“可排期”= 正常候选 + 补排期风险候选。
PLANNABLE_STATUSES = NORMAL_PLANNABLE_STATUSES + RISK_PLANNABLE_STATUSES

# 关闭来源：同一个“已关闭”，必须能区分是谁关的。
CLOSE_SOURCE_REVIEW = 'review_reject'
CLOSE_SOURCE_VERSION = 'version_plan_drop'
CLOSE_SOURCE_MANUAL = 'manual_close'
CLOSE_SOURCES = [CLOSE_SOURCE_REVIEW, CLOSE_SOURCE_VERSION, CLOSE_SOURCE_MANUAL]
CLOSE_SOURCE_LABELS = {
    CLOSE_SOURCE_REVIEW: '需求评审不做',
    CLOSE_SOURCE_VERSION: '版本规划不做',
    CLOSE_SOURCE_MANUAL: '人工关闭',
}

# ---------------------------------------------------------------- 列表页阶段导航
# 主页面只暴露 5 个阶段，细分状态放到第二层，避免把 16 个内部状态铺成按钮墙。
STAGE_GROUPS = [
    {
        'key': 'pending', 'no': '01', 'name': '待处理', 'short': '评审 / 优先级 / 方案',
        'statuses': ['待评审', '待优先级确认', '待方案锁定'],
        'desc': '需求刚进来，先完成评审、优先级确认和方案锁定。',
        'next': '完成评审 · 确认优先级 · 补齐方案资料',
    },
    {
        'key': 'schedule', 'no': '02', 'name': '方案与分解', 'short': '方案锁定 / 任务分解',
        'statuses': ['方案已锁定', '任务分解中'],
        'desc': '方案已锁定，正在纳入版本并拆任务；无版本也可先拆，但发起转测前必须补齐。',
        'next': '纳入版本 · 完成任务分解',
    },
    {
        'key': 'dev', 'no': '03', 'name': '开发', 'short': '开发中 / 自测完成',
        'statuses': ['开发中', '自测完成'],
        'desc': '研发正在实现或已完成自测，准备上库。',
        'next': '记录开发进展 · 完成自测 · 提交上库',
    },
    {
        'key': 'test', 'no': '04', 'name': '测试', 'short': '构建 / 冒烟 / 转测',
        'statuses': ['上库审查', '已构建', '冒烟通过', '待转测', '转测中'],
        'desc': '代码已提交，正在构建、冒烟或转测；重点看转测遗留和临期项。',
        'next': '完成上库审查 · 发起转测 · 跟进转测结论',
    },
    {
        'key': 'delivery', 'no': '05', 'name': '验收交付', 'short': '验收 / 入库 / 出库',
        'statuses': ['待验收确认', '验收通过', '已入库', '已出库'],
        'desc': '测试已通过，进入客户验收、入库和出库。',
        'next': '完成验收 · 办理入库 · 办理出库',
    },
]

STAGE_CLOSED = {
    'key': 'closed', 'no': '—', 'name': '已关闭', 'short': '异常出口',
    'statuses': [STATUS_CLOSED],
    'desc': '需求评审不做、版本规划不做或人工关闭；可从任意阶段关闭。',
    'next': '查看关闭来源 · 必要时恢复',
}

STAGE_BY_STATUS = {}
for _g in STAGE_GROUPS + [STAGE_CLOSED]:
    for _s in _g['statuses']:
        STAGE_BY_STATUS[_s] = _g

# 表格“下一步”动作：只给一个主动作，详情页再展开。
NEXT_STEP = {
    '待评审': {'label': '去评审', 'tab': 'overview', 'kind': 'primary'},
    '待优先级确认': {'label': '确认优先级', 'tab': 'overview', 'kind': 'primary'},
    '待方案锁定': {'label': '锁方案', 'tab': 'scheme', 'kind': 'primary'},
    '方案已锁定': {'label': '看下一步', 'tab': 'scheme', 'kind': 'primary'},
    '任务分解中': {'label': '开始开发', 'tab': 'dev', 'kind': 'primary'},
    '开发中': {'label': '去自测', 'tab': 'dev', 'kind': 'primary'},
    '自测完成': {'label': '去上库', 'tab': 'build', 'kind': 'primary'},
    '上库审查': {'label': '去构建', 'tab': 'build', 'kind': 'primary'},
    '已构建': {'label': '去冒烟', 'tab': 'build', 'kind': 'normal'},
    '冒烟通过': {'label': '发起转测', 'tab': 'build', 'kind': 'primary'},
    '待转测': {'label': '查看转测', 'tab': 'build', 'kind': 'normal'},
    '转测中': {'label': '跟进转测', 'tab': 'build', 'kind': 'normal'},
    '待验收确认': {'label': '去验收', 'tab': 'delivery', 'kind': 'primary'},
    '验收通过': {'label': '去入库', 'tab': 'delivery', 'kind': 'primary'},
    '已入库': {'label': '去出库', 'tab': 'delivery', 'kind': 'primary'},
    '已出库': {'label': '查看交付', 'tab': 'records', 'kind': 'normal'},
    STATUS_CLOSED: {'label': '查看关闭', 'tab': 'overview', 'kind': 'normal'},
}
