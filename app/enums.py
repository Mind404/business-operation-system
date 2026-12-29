# -*- coding: utf-8 -*-
"""全站状态字典的唯一注册表（v17.11.2.0）

背景：历史上缺陷状态、需求状态、审批实例状态、转测轮次状态各自在
qt_db / demand_status / workflow_routes 里各写一份，界面文案又在模板里
硬编码，导致同一个状态出现多种写法。

约定：
  * 这里只保存「状态码 ↔ 界面文案 ↔ 颜色」的映射，不改任何库里的存量值；
  * 业务代码与模板只通过 label()/color()/options() 取文案，不再自己写字典；
  * 新增状态只改这一个文件，避免再出现第三份字典。
"""

# ---------------------------------------------------------------- 缺陷
# 库里历史值 '已解决' 保留为内部码（统计与结论码与它同字），界面显示“待验证”。
DEFECT_STATUS = ['待修复', '修复中', '已解决', '已关闭', '挂起']
DEFECT_STATUS_UI = ['待修复', '修复中', '待验证', '已关闭', '挂起']
DEFECT_STATUS_LABEL = {
    '待定位': '待修复',
    '待修复': '待修复',
    '修复中': '修复中',
    '已解决': '待验证',
    '已关闭': '已关闭',
    '挂起': '挂起',
}
DEFECT_STATUS_VALUE = {
    '待修复': '待修复',
    '修复中': '修复中',
    '待验证': '已解决',
    '已关闭': '已关闭',
    '挂起': '挂起',
}
DEFECT_STATUS_COLOR = {
    '待修复': '#b42318',
    '修复中': '#b54708',
    '待验证': '#175cd3',
    '已关闭': '#475467',
    '挂起': '#6941c6',
}

# ---------------------------------------------------------------- 转测轮次
ROUND_STATUS = ['准备中', '测试中', '已完成', '已归档']
ROUND_STATUS_COLOR = {
    '准备中': '#475467',
    '测试中': '#175cd3',
    '已完成': '#067647',
    '已归档': '#6941c6',
}

# ---------------------------------------------------------------- 需求
DEMAND_STATUS = ['待评审', '待方案', '方案已定', '待排期', '交付中',
                 '待验收确认', '验收通过', '已发布', '已关闭']
RISK_PLANNABLE_STATUSES = ['交付中', '待验收确认', '验收通过']

# 旧版本（v16.4）状态 → v17 状态。只用于存量数据归一化，不参与新流程。
LEGACY_STATUS_MAP = {
    '待优先级确认': '待评审',
    '待方案锁定': '待方案',
    '方案已锁定': '方案已定',
    '任务分解中': '交付中',
    '开发中': '交付中',
    '自测完成': '交付中',
    '上库审查': '交付中',
    '已构建': '交付中',
    '冒烟通过': '交付中',
    '待转测': '交付中',
    '转测中': '交付中',
    '已入库': '已发布',
    '已出库': '已发布',
}

# ---------------------------------------------------------------- 审批实例
WORKFLOW_STATUS_CN = {
    'running': '进行中',
    'completed': '已完成',
    'rejected': '已驳回',
    'cancelled': '已取消',
    'error': '异常',
    'draft': '草稿',
}

_DOMAINS = {
    'defect': DEFECT_STATUS_UI,
    'round': ROUND_STATUS,
    'demand': DEMAND_STATUS,
    'workflow': list(WORKFLOW_STATUS_CN.values()),
}


def defect_label(value):
    """缺陷内部状态码 → 界面文案（历史值一起收敛）。"""
    v = (value or '').strip()
    return DEFECT_STATUS_LABEL.get(v, v)


def defect_value(label):
    """界面文案 → 内部状态码。"""
    v = (label or '').strip()
    return DEFECT_STATUS_VALUE.get(v, v)


def workflow_label(code):
    return WORKFLOW_STATUS_CN.get((code or '').strip(), code)


def label(domain, value):
    """统一取文案入口：domain ∈ defect/round/demand/workflow。"""
    if domain == 'defect':
        return defect_label(value)
    if domain == 'workflow':
        return workflow_label(value)
    return (value or '').strip()


def color(domain, value):
    if domain == 'defect':
        return DEFECT_STATUS_COLOR.get(defect_label(value), '#475467')
    if domain == 'round':
        return ROUND_STATUS_COLOR.get((value or '').strip(), '#475467')
    return '#475467'


def options(domain):
    """下拉选项来源：模板/接口都从这里取，不再各写一份。"""
    return list(_DOMAINS.get(domain, []))
