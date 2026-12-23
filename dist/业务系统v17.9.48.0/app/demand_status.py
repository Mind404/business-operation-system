# -*- coding: utf-8 -*-
"""需求工单状态契约（v17.4.3.0）

需求工单只负责「需求定义 → 评审 → 方案 → 验收标准 → 需求闭环确认」。
开发、构建、冒烟、转测、测试、版本发布分别由 WBS、部门测试、版本规划承接。
版本规划插件也从这里取状态集合，避免再手抄一份。
只定义状态语义，不引入 Flask / 插件依赖，两个插件可以安全共用。
"""

STATUS_NEW = '待评审'
STATUS_TEST_PLAN = '待测试方案'
STATUS_HOLD = '挂起'
STATUS_CLOSED = '已关闭'

# 需求工单状态：一条需求从进入到关闭，最多经过这几个节点。
STATUS_FLOW = [
    '待评审', '待方案', STATUS_TEST_PLAN, '方案已定', '交付中',
    '待验收确认', '验收通过', '已发布', STATUS_HOLD, '已关闭',
]

# 仍在流程里的状态（不含关闭）；挂起也占一个位置，但不能继续推进。
ACTIVE_STATUSES = ['待评审', '待方案', STATUS_TEST_PLAN, '方案已定', '交付中',
                   '待验收确认', '验收通过', STATUS_HOLD]
# 需求人已确认、可进入版本发布的状态
CONFIRMED_STATUSES = ['验收通过', '已发布']
# 版本规划可以纳入/已纳入的需求状态（方案已定后即可排版本）
PLANNABLE_STATUSES = ['方案已定', '交付中', '待验收确认', '验收通过', '已发布']
# 已交付完成，不再参与新版本
DONE_STATUSES = ['已发布', STATUS_CLOSED]
OPEN_STATUSES = ['待评审', '待方案', STATUS_TEST_PLAN, '方案已定', '交付中',
                  '待验收确认', '验收通过']

# 方案锁定前的状态，统一留在需求池「待处理」，不提前进入版本候选。
# 待测试方案：实现方案已锁定，但测试用例/测试方法还没由测试方案确认人锁定，
# 版本规划不能提前纳入，避免把没测试方案的版本需求拉进版本。
PRE_PLAN_STATUSES = ['待评审', '待方案', STATUS_TEST_PLAN]
# 正常版本候选：方案已定
PLANNING_READY_STATUSES = ['方案已定']
NORMAL_PLANNABLE_STATUSES = list(PLANNING_READY_STATUSES)
# 补排期风险候选：已经进入交付甚至已确认，但仍没有版本号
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

# 关闭来源：同一个“已关闭”，必须能区分是谁关的。
CLOSE_SOURCE_REVIEW = 'review_reject'
CLOSE_SOURCE_VERSION = 'version_plan_drop'
CLOSE_SOURCE_MANUAL = 'manual_close'
CLOSE_SOURCE_LOOP = 'loop_confirm'
CLOSE_SOURCE_RELEASE_AUTO = 'release_auto'
# v17.9.46.0：计划外需求——不排版本，直接进 WBS 交付，干完回需求工单结项。
CLOSE_SOURCE_WBS = 'wbs_done'
CLOSE_SOURCES = [CLOSE_SOURCE_REVIEW, CLOSE_SOURCE_VERSION, CLOSE_SOURCE_MANUAL,
                 CLOSE_SOURCE_WBS, CLOSE_SOURCE_RELEASE_AUTO, CLOSE_SOURCE_LOOP]
CLOSE_SOURCE_LABELS = {
    CLOSE_SOURCE_REVIEW: '需求评审不做',
    CLOSE_SOURCE_VERSION: '版本规划不做',
    CLOSE_SOURCE_MANUAL: '人工关闭',
    CLOSE_SOURCE_WBS: '纳入WBS完成·未进版本',
    CLOSE_SOURCE_LOOP: '需求闭环确认',
    CLOSE_SOURCE_RELEASE_AUTO: '版本发布自动关闭',
}

# 关闭类型只有两种，避免“关了但不知道为什么关”：做到的结项、不做的取消。
CLOSE_TYPE_DONE = 'done'
CLOSE_TYPE_CANCEL = 'cancel'
CLOSE_TYPE_LABELS = {CLOSE_TYPE_DONE: '完成结项', CLOSE_TYPE_CANCEL: '取消结项'}
# 结项类型由关闭来源推导，老数据没有 close_type 也能正确归档。
CLOSE_TYPE_BY_SOURCE = {
    CLOSE_SOURCE_WBS: CLOSE_TYPE_DONE,
    CLOSE_SOURCE_RELEASE_AUTO: CLOSE_TYPE_DONE,
    CLOSE_SOURCE_LOOP: CLOSE_TYPE_DONE,
    CLOSE_SOURCE_MANUAL: CLOSE_TYPE_CANCEL,
    CLOSE_SOURCE_REVIEW: CLOSE_TYPE_CANCEL,
    CLOSE_SOURCE_VERSION: CLOSE_TYPE_CANCEL,
}


def close_type_of(order):
    """取结项类型：优先用库里显式写的 close_type，缺省按关闭来源推导。"""
    raw = ''
    try:
        raw = (order['close_type'] or '').strip()
    except Exception:
        raw = ''
    if raw in CLOSE_TYPE_LABELS:
        return raw
    try:
        src = (order['close_source'] or '').strip()
    except Exception:
        src = ''
    return CLOSE_TYPE_BY_SOURCE.get(src, '')

# ---------------------------------------------------------------- 列表页阶段导航
# 需求工单主页面只暴露 5 个阶段，避免把内部状态铺成按钮墙。
STAGE_GROUPS = [
    {
        'key': 'pending', 'no': '01', 'name': '待处理', 'short': '评审 / 方案',
        'statuses': ['待评审', '待方案', STATUS_TEST_PLAN],
        'desc': '需求刚进来，先完成评审，再补齐实现方案、验收标准和测试方案。',
        'next': '完成评审 · 指定方案 · 锁定测试方案',
    },
    {
        'key': 'scheme', 'no': '02', 'name': '方案已定', 'short': '等待排版本 / 已排版本',
        'statuses': ['方案已定'],
        'desc': '方案和验收标准已锁定，等待版本规划纳入，或已纳入某版本。',
        'next': '到版本规划纳入版本 · 在 WBS 拆交付任务',
    },
    {
        'key': 'delivery', 'no': '03', 'name': '交付中', 'short': 'WBS / 构建 / 冒烟 / 转测',
        'statuses': ['交付中'],
        'desc': '研发和测试在 WBS、部门测试里推进；需求工单只保留结论和回看入口。',
        'next': '在 WBS 跟进交付任务 · 在部门测试查看测试结论',
    },
    {
        'key': 'confirm', 'no': '04', 'name': '需求闭环确认', 'short': '版本 / WBS / 测试一屏核对',
        'statuses': ['待验收确认', '验收通过'],
        'desc': '把版本规划、WBS 交付、部门测试三处结论汇到一屏；确认完成后再关闭。',
        'next': '核对三项结论 · 催办未完成项 · 确认闭环',
    },
    {
        'key': 'done', 'no': '05', 'name': '已发布（历史）', 'short': '旧版闭环记录',
        'statuses': ['已发布'],
        'desc': '旧版流程的发布即闭环记录；新流程发布后还要由需求提出人确认关闭。',
        'next': '查看发布版本 · 回看历史明细',
    },
    {
        'key': 'hold', 'no': '06', 'name': '已挂起', 'short': '版本规划暂停',
        'statuses': [STATUS_HOLD],
        'desc': '版本规划把需求挂起，需求工单同步暂停，不能再评审、排期或提交验收确认。',
        'next': '到版本规划需求池恢复 · 恢复后回到挂起前状态',
    },
]

STAGE_CLOSED = {
    'key': 'closed', 'no': '—', 'name': '已关闭', 'short': '最终归档',
    'statuses': [STATUS_CLOSED],
    'desc': '两种结项：做到的（纳入 WBS 完成 / 版本发布自动关闭）和取消的（评审不做、版本不做、人工取消）；依据在工单里留痕。',
    'next': '查看结项依据与履历 · 取消的由管理员恢复',
}

STAGE_BY_STATUS = {}
for _g in STAGE_GROUPS + [STAGE_CLOSED]:
    for _s in _g['statuses']:
        STAGE_BY_STATUS[_s] = _g


# 列表状态视图：把内部状态和 WBS/部门测试的实时进展收敛成可点击的业务节点。
# key 只用于列表筛选，不写回数据库；label 是用户看到的业务语言。
WORKFLOW_VIEWS = [
    {'key': 'all', 'label': '全部', 'hint': '当前筛选范围的全部需求'},
    {'key': 'review_reject', 'label': '评审不做', 'hint': '评审结论为不做，已按评审驳回关闭'},
    {'key': 'reviewing', 'label': '正在评审', 'hint': '等待需求确认人给出做/不做结论'},
    {'key': 'scheme', 'label': '待制定方案', 'hint': '评审已通过，等待方案负责人写方案与验收标准'},
    {'key': 'test_design', 'label': '待测试方案', 'hint': '方案已锁定，等待测试方案确认人编写并锁定测试用例'},
    {'key': 'version', 'label': '待排版本', 'hint': '方案已锁定，等待版本规划纳入版本'},
    {'key': 'wbs_done', 'label': '待结项', 'hint': '未排版本但 WBS 已全部完成，等需求负责人结项'},
    {'key': 'developing', 'label': '正在开发', 'hint': '已进入交付，WBS 还有未完成任务'},
    {'key': 'testing', 'label': '正在测试', 'hint': '已转测或在部门测试执行中'},
    {'key': 'confirm', 'label': '待闭环', 'hint': '测试完成，等待需求提出人/确认人闭环'},
    {'key': 'closed', 'label': '已闭环', 'hint': '已发布，或按人工/版本规划关闭'},
    {'key': 'hold', 'label': '已挂起', 'hint': '版本规划暂停，等待恢复'},
]
WORKFLOW_VIEW_KEYS = {v['key'] for v in WORKFLOW_VIEWS}
WORKFLOW_VIEW_LABELS = {v['key']: v['label'] for v in WORKFLOW_VIEWS}


# 列表/详情统一显示名：内部状态保留兼容，界面只暴露收敛后的 6 个业务状态 + 异常出口。
STATUS_LABELS = {
    '待评审': '待评审',
    '待方案': '已立项',
    STATUS_TEST_PLAN: '待测试方案',
    '方案已定': '待排版本',
    '交付中': '交付中',
    '待验收确认': '待确认',
    '验收通过': '已确认',
    '已发布': '已发布',
    STATUS_HOLD: '已挂起',
    STATUS_CLOSED: '已关闭',
}
# 表格“下一步”动作：只给一个主动作，详情页再展开。
NEXT_STEP = {
    '待评审': {'label': '去评审', 'tab': 'overview', 'kind': 'primary'},
    '待方案': {'label': '写方案', 'tab': 'scheme', 'kind': 'primary'},
    STATUS_TEST_PLAN: {'label': '做测试方案', 'tab': 'test_design', 'kind': 'primary'},
    '方案已定': {'label': '去排版本', 'tab': 'scheme', 'kind': 'primary'},
    '交付中': {'label': '查看交付', 'tab': 'records', 'kind': 'normal'},
    '待验收确认': {'label': '去闭环确认', 'tab': 'confirm', 'kind': 'primary'},
    '验收通过': {'label': '等待发布', 'tab': 'records', 'kind': 'normal'},
    '已发布': {'label': '查看结论', 'tab': 'records', 'kind': 'normal'},
    STATUS_HOLD: {'label': '查看挂起', 'tab': 'overview', 'kind': 'normal'},
    STATUS_CLOSED: {'label': '查看关闭', 'tab': 'overview', 'kind': 'normal'},
}


def normalize_status(status):
    """把旧状态归一化为 v17 状态；未知状态原样返回。"""
    return LEGACY_STATUS_MAP.get((status or '').strip(), status)

# ---------------------------------------------------------------- 规划归属（版本规划 5 桶）
# 需求工单是唯一状态源；这里只做「需求状态 -> 规划归属」的派生，不写库。
# 需求工单页与版本规划需求池页必须共用本函数，禁止各写一套。
PLAN_BUCKETS = ['待过滤', '规划池', '已排期', '挂起', '不做']
PLAN_EXCLUDED = '不纳入规划'
PLAN_BUCKET_TAG = {'待过滤': 't-wait', '规划池': 't-pool', '已排期': 't-plan',
                   '挂起': 't-hold', '不做': 't-no', PLAN_EXCLUDED: 't-no'}
PLAN_BUCKET_HINTS = {
    '待过滤': '待评审 / 待立项 / 资料不全 / 漏排期',
    '规划池': '方案已定、资料齐全、尚未排期',
    '已排期': '已写入具体产品 + 版本号',
    '挂起': '版本规划暂停，保留原因',
    '不做': '版本规划明确不做，可恢复',
}
PLAN_BUCKET_REASON_LABELS = {
    '待评审': '待评审',
    '待立项': '待立项',
    '资料不全': '资料不全',
    '漏排期': '漏排期',
    '可排期': '可排期',
    '已排期': '已排期',
    '已发布历史': '已发布 / 已归档',
    '版本规划不做': '版本规划不做',
    '需求挂起': '需求挂起',
    '版本异常': '版本异常',
    '不纳入规划': '不纳入规划',
}


def _row_get(row, key, default=''):
    """兼容 dict / sqlite3.Row 的取值。"""
    if row is None:
        return default
    try:
        value = row[key]
    except Exception:
        return default
    return default if value is None else value



def missing_plan_fields(order):
    """资料完整度（用于提示，不直接作为排期硬门槛）。

    产品、验收标准是真正影响排期和验收的字段；需求来源、业务价值只是建议补齐，
    不能因为它们没填就把方案已锁定的需求挡在规划池外，否则一人多岗时很容易卡流程。
    """
    missing = []
    if not (_row_get(order, 'product_code') or '').strip():
        missing.append('产品')
    if not ((_row_get(order, 'customer_name') or '').strip()
            or (_row_get(order, 'source_ref') or '').strip()
            or (_row_get(order, 'source') or '').strip()):
        missing.append('需求来源')
    if not (_row_get(order, 'description') or '').strip():
        missing.append('业务价值')
    if not (_row_get(order, 'acceptance') or '').strip():
        missing.append('验收标准')
    return missing


def blocking_plan_fields(order):
    """真正阻塞进入规划池的字段；软字段只提示。"""
    hard = []
    if not (_row_get(order, 'product_code') or '').strip():
        hard.append('产品')
    if not (_row_get(order, 'acceptance') or '').strip():
        hard.append('验收标准')
    return hard


def soft_plan_fields(order):
    """建议补齐但不阻塞排期的资料。"""
    return [f for f in missing_plan_fields(order) if f not in ('产品', '验收标准')]

def plan_bucket_info(order, plan_record=None, version_status='', missing=None):
    """把需求工单状态派生为版本规划 5 桶。

    返回 dict：
      bucket: 待过滤 / 规划池 / 已排期 / 挂起 / 不做；'' 表示不进入规划视图
      reason: 展示用原因（待评审、待立项、资料不全、漏排期、已发布历史...）
      history: 是否已发布/已归档历史
      excluded: 是否属于「不纳入规划」（评审驳回、人工关闭、闭环关闭等）
      status: 原始需求状态
    """
    status = (_row_get(order, 'status') or '').strip()
    close_source = (_row_get(order, 'close_source') or '').strip()
    version_no = (_row_get(order, 'version_no') or '').strip()
    record_state = (_row_get(plan_record, 'state') or '').strip()
    missing = list(missing or [])
    soft = [f for f in missing if f not in ('产品', '验收标准')]
    hard = [f for f in missing if f in ('产品', '验收标准')]

    # 版本规划自己的两个处置，优先级最高；但「不做」只认版本规划关闭。
    if record_state == '不做' or close_source == CLOSE_SOURCE_VERSION:
        return {'bucket': '不做', 'reason': '版本规划不做', 'history': False,
                'excluded': False, 'status': status}
    if status == STATUS_HOLD:
        return {'bucket': '挂起', 'reason': '需求挂起', 'history': False,
                'excluded': False, 'status': status}

    # 评审驳回、人工关闭、闭环关闭等：不属于「不做」，也不进入规划 5 桶。
    if status == STATUS_CLOSED:
        ctype = close_type_of(order)
        if ctype == CLOSE_TYPE_DONE:
            return {'bucket': '', 'reason': 'WBS 完成·未进版本', 'history': True,
                    'excluded': True, 'status': status, 'close_type': ctype}
        return {'bucket': '', 'reason': '不纳入规划', 'history': True,
                'excluded': True, 'status': status, 'close_type': ctype}

    # 已写入版本号：已排期；版本已发布/归档的降级为灰色历史。
    # 已发布但没有版本号属于历史脏数据，仍放在“已排期·版本异常”，避免历史需求消失。
    if version_no or status == '已发布':
        is_history = version_status in ('已发布', '已归档') or status == '已发布'
        if not version_no:
            reason = '版本异常'
        elif is_history:
            reason = '已发布历史'
        else:
            reason = '已排期'
        return {'bucket': '已排期', 'reason': reason, 'history': bool(is_history),
                'excluded': False, 'status': status,
                'version_missing': not bool(version_no)}

    # 方案锁定前：待过滤。
    if status in PRE_PLAN_STATUSES:
        reason = '待评审' if status == STATUS_NEW else ('待测试方案' if status == STATUS_TEST_PLAN else '待立项')
        return {'bucket': '待过滤', 'reason': reason,
                'history': False, 'excluded': False, 'status': status}

    # 方案已定：只有产品/验收标准缺失才阻塞；来源、业务价值只提示补齐。
    if status in PLANNING_READY_STATUSES:
        if hard:
            return {'bucket': '待过滤', 'reason': '资料不全', 'history': False,
                    'excluded': False, 'status': status, 'missing': hard,
                    'soft_missing': soft}
        return {'bucket': '规划池', 'reason': '可排期', 'history': False,
                'excluded': False, 'status': status, 'soft_missing': soft}

    # 已经进入交付/验收但还没有版本号：这是漏排期风险，仍归待过滤。
    if status in RISK_PLANNABLE_STATUSES or status == '已发布':
        return {'bucket': '待过滤', 'reason': '漏排期', 'history': False,
                'excluded': False, 'status': status}

    return {'bucket': '', 'reason': '不纳入规划', 'history': False,
            'excluded': False, 'status': status}
