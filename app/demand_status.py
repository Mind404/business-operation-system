# -*- coding: utf-8 -*-
"""需求工单状态契约（v16.3.0.0）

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

# 正常版本候选：已过评审、已确认优先级，尚未进入开发。
NORMAL_PLANNABLE_STATUSES = ['待方案锁定', '方案已锁定', '任务分解中']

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
