# 数据模型：转测任务 → 迭代版本；任务级需求/测试点/用例；迭代继承用例并产生执行记录
from datetime import datetime
from sqlalchemy import (Column, Integer, String, Boolean, DateTime, Text,
                        ForeignKey, UniqueConstraint)
from database import Base


def next_code(db, model, campaign_id: int = None, prefix: str = "") -> str:
    """生成全库递增业务编号（如 REQ-001）。
    只统计符合「前缀-纯数字」格式的既有编号，自定义编号（如 REQ-A1）不参与取号。
    campaign_id 参数暂时保留但不参与查询，实现跨任务共用后的全库编号。"""
    codes = [c for (c,) in db.query(model.code).filter(
        model.code.isnot(None)).all()]
    max_no = 0
    for c in codes:
        if isinstance(c, str) and c.startswith(prefix + "-"):
            tail = c[len(prefix) + 1:]
            if tail.isdigit():
                max_no = max(max_no, int(tail))
    return f"{prefix}-{max_no + 1:03d}"


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    username = Column(String(50), unique=True, nullable=False, index=True)
    password_hash = Column(String(200), nullable=False)
    display_name = Column(String(50), nullable=False)
    role = Column(String(20), default="user")  # admin / user（研发人员）/ guest（访客）
    active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.now)


class Campaign(Base):
    """转测任务：项目经理发起，包含多个迭代版本，最终发布并归档"""
    __tablename__ = "campaigns"
    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False)
    description = Column(Text, default="")
    target_version = Column(String(50), default="")      # 目标发布版本
    plan_release_date = Column(String(20), default="")   # 计划发布日期
    owner_id = Column(Integer, ForeignKey("users.id"))
    status = Column(String(20), default="active")        # active / archived
    created_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime, default=datetime.now)
    archived_at = Column(DateTime, nullable=True)


class Round(Base):
    """迭代版本：一个转测任务内的一个版本迭代"""
    __tablename__ = "rounds"
    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False)           # 迭代目标
    description = Column(Text, default="")
    created_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime, default=datetime.now)
    campaign_id = Column(Integer, ForeignKey("campaigns.id"), index=True)
    iteration_no = Column(Integer, default=0)            # 任务内迭代序号
    version_no = Column(String(50), default="")          # 迭代版本号，如 V2.1.2
    is_release = Column(Boolean, default=False)          # 是否为发布版本
    start_date = Column(String(20), default="")
    end_date = Column(String(20), default="")


class RequirementItem(Base):
    """任务级需求池：需求编号在任务内唯一"""
    __tablename__ = "requirement_items"
    id = Column(Integer, primary_key=True)
    campaign_id = Column(Integer, ForeignKey("campaigns.id"), index=True)
    code = Column(String(50), default="", index=True)    # 需求编号
    title = Column(String(255), nullable=False)          # 需求标题
    description = Column(Text, default="")               # 需求描述
    priority = Column(String(20), default="中")          # 优先级
    req_type = Column(String(50), default="")            # 需求类型
    source = Column(String(50), default="新增设计")        # 需求类别（新增设计/回归缺陷/基线功能）
    system_type = Column(String(50), default="")         # 体制类型（移动通信/物联网）
    module = Column(String(100), default="")             # 所属模块
    developer = Column(String(50), default="")           # 研发人员
    tester = Column(String(50), default="")              # 测试人员
    acceptance = Column(Text, default="")                # 验收标准
    deleted_at = Column(DateTime, nullable=True)         # 软删除时间（非空即在回收站）
    deleted_by = Column(Integer, nullable=True)          # 执行删除的用户
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now)


class IterationRequirement(Base):
    """迭代 × 需求 的覆盖关系"""
    __tablename__ = "iteration_requirements"
    id = Column(Integer, primary_key=True)
    round_id = Column(Integer, ForeignKey("rounds.id"), index=True)
    requirement_id = Column(Integer, ForeignKey("requirement_items.id"), index=True)
    covered = Column(Boolean, default=True)
    updated_at = Column(DateTime, default=datetime.now)


class TestPoint(Base):
    """测试点：任务级，挂在需求下，作为用例设计输入"""
    __tablename__ = "test_points"
    id = Column(Integer, primary_key=True)
    campaign_id = Column(Integer, ForeignKey("campaigns.id"), index=True)
    code = Column(String(50), default="", index=True)    # 测试点编号
    requirement_id = Column(Integer, ForeignKey("requirement_items.id"), index=True)
    title = Column(String(255), nullable=False)          # 测试点标题
    design_method = Column(String(100), default="")      # 设计方法
    expected = Column(Text, default="")                  # 预期结果
    deleted_at = Column(DateTime, nullable=True)         # 软删除时间
    deleted_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now)


class TestCase(Base):
    """用例库：任务级，跨迭代复用；迭代只记录继承关系与执行结果"""
    __tablename__ = "test_cases"
    id = Column(Integer, primary_key=True)
    campaign_id = Column(Integer, ForeignKey("campaigns.id"), index=True)
    code = Column(String(50), default="", index=True)    # 用例编号
    ref_code = Column(String(100), default="", index=True)  # 第三方测试用例编号（如 TC_AS_6_1_1），用于报告导入匹配
    title = Column(String(255), nullable=False)          # 用例标题
    requirement_id = Column(Integer, ForeignKey("requirement_items.id"), index=True)
    test_point_id = Column(Integer, ForeignKey("test_points.id"), index=True)
    priority = Column(String(20), default="中")
    case_type = Column(String(50), default="")           # 用例类型（手动 / 自动化）
    test_env = Column(String(50), default="")            # 测试环境（内场 / 外场）
    module = Column(String(100), default="")             # 所属模块（已废弃，仅存量数据保留）
    precondition = Column(Text, default="")              # 前置条件
    steps = Column(Text, default="")                     # 步骤
    expected = Column(Text, default="")                  # 预期结果
    review_status = Column(String(20), default="draft")  # draft / reviewing / approved / rejected
    final_reviewed_at = Column(DateTime, nullable=True)  # 最终评审时间（全部通过或首次打回）
    deleted_at = Column(DateTime, nullable=True)         # 软删除时间
    deleted_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now)


class CaseReviewer(Base):
    """用例指定评审人：提交评审时选定，会签制"""
    __tablename__ = "case_reviewers"
    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("test_cases.id"), index=True)
    reviewer_id = Column(Integer, ForeignKey("users.id"))
    decision = Column(String(20), default="pending")     # pending / approved / rejected
    remark = Column(Text, default="")
    reviewed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now)


class CaseReviewLog(Base):
    """用例评审动作流水：提交/通过/不通过"""
    __tablename__ = "case_review_logs"
    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("test_cases.id"), index=True)
    action = Column(String(20))                          # submit / approve / reject
    operator_id = Column(Integer, ForeignKey("users.id"))
    remark = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.now)


class IterationCase(Base):
    """迭代继承的用例"""
    __tablename__ = "iteration_cases"
    id = Column(Integer, primary_key=True)
    round_id = Column(Integer, ForeignKey("rounds.id"), index=True)
    case_id = Column(Integer, ForeignKey("test_cases.id"), index=True)
    created_at = Column(DateTime, default=datetime.now)


class IterationCaseExclusion(Base):
    """迭代执行列表单条排除记录：移出用例仅隐藏本条用例，
    所属需求保留在测试范围，同需求下其他用例不受影响"""
    __tablename__ = "iteration_case_exclusions"
    __table_args__ = (UniqueConstraint("round_id", "case_id",
                                       name="uq_round_case_exclusion"),)
    id = Column(Integer, primary_key=True)
    round_id = Column(Integer, ForeignKey("rounds.id"), index=True)
    case_id = Column(Integer, ForeignKey("test_cases.id"), index=True)
    created_at = Column(DateTime, default=datetime.now)


class TestExecution(Base):
    """迭代 × 用例的执行结果"""
    __tablename__ = "test_executions"
    id = Column(Integer, primary_key=True)
    round_id = Column(Integer, ForeignKey("rounds.id"), index=True)
    case_id = Column(Integer, ForeignKey("test_cases.id"), index=True)
    result = Column(String(20), default="")              # pass / fail / blocked / notrun
    actual = Column(Text, default="")                    # 实际结果
    executor = Column(String(50), default="")            # 执行人
    exec_date = Column(String(20), default="")           # 执行日期
    bug_no = Column(String(500), default="")             # 缺陷描述（文本或 http(s) 链接，如禅道）
    defect_status = Column(String(20), default="待修复")  # 缺陷状态：待定位 / 待修复 / 已解决
    remark = Column(Text, default="")                    # 备注
    attachment_name = Column(String(200), default="")    # 原始记录附件：原文件名
    attachment_path = Column(String(300), default="")    # 原始记录附件：存储路径
    updated_at = Column(DateTime, default=datetime.now)


class TransferOrder(Base):
    """转测单：每个迭代一份表单，仅保存不流转"""
    __tablename__ = "transfer_orders"
    id = Column(Integer, primary_key=True)
    round_id = Column(Integer, ForeignKey("rounds.id"), index=True)
    software_version = Column(String(200), default="")   # 软件版本编号
    hw_sn = Column(String(200), default="")              # 硬件型号
    download_url = Column(String(500), default="")
    product_manager = Column(String(100), default="")    # 产品经理
    test_manager = Column(String(100), default="")       # 测试经理
    new_features = Column(Text, default="")              # 新增设计（展示文本，由所选需求生成）
    new_feature_req_ids = Column(Text, default="")       # 新增设计对应的需求 ID 列表（JSON）
    regression_defects = Column(Text, default="")        # 回归缺陷（展示文本，由所选缺陷生成）
    regression_defect_nos = Column(Text, default="")     # 回归缺陷对应的缺陷编号列表（JSON）
    basic_features = Column(Text, default="")            # 基线功能（展示文本，由所选需求生成）
    basic_feature_req_ids = Column(Text, default="")     # 基线功能对应的需求 ID 列表（JSON）
    focus_points = Column(Text, default="")              # 重点关注
    updated_by = Column(Integer, ForeignKey("users.id"))
    updated_at = Column(DateTime, default=datetime.now)


class TestReport(Base):
    """转测报告：记录 URL，点击跳转打开"""
    __tablename__ = "test_reports"
    id = Column(Integer, primary_key=True)
    round_id = Column(Integer, ForeignKey("rounds.id"), index=True)
    title = Column(String(255), default="")
    url = Column(String(500), default="")
    uploaded_by = Column(Integer, ForeignKey("users.id"))
    uploaded_at = Column(DateTime, default=datetime.now)


class ReportDraft(Base):
    """测试报告模板变量草稿：每个迭代一份，编辑内容可保存（参考转测单）"""
    __tablename__ = "report_drafts"
    id = Column(Integer, primary_key=True)
    round_id = Column(Integer, ForeignKey("rounds.id"), index=True)
    report_title = Column(String(255), default="")
    product_name = Column(String(200), default="")
    writer = Column(String(100), default="")
    reviewer = Column(String(100), default="")
    approver = Column(String(100), default="")
    env_desc = Column(String(500), default="")
    conclusion = Column(Text, default="")
    risks = Column(Text, default="")
    remark = Column(Text, default="")
    updated_by = Column(Integer, ForeignKey("users.id"))
    updated_at = Column(DateTime, default=datetime.now)


class Defect(Base):
    """缺陷：独立缺陷库，除描述外其余关联项均可为空；有迭代+用例时联动执行记录"""
    __tablename__ = "defects"
    id = Column(Integer, primary_key=True)
    campaign_id = Column(Integer, ForeignKey("campaigns.id"), nullable=True, index=True)
    round_id = Column(Integer, ForeignKey("rounds.id"), nullable=True, index=True)
    requirement_id = Column(Integer, ForeignKey("requirement_items.id"),
                            nullable=True, index=True)
    case_id = Column(Integer, ForeignKey("test_cases.id"), nullable=True, index=True)
    test_point_id = Column(Integer, ForeignKey("test_points.id"),
                           nullable=True, index=True)   # 关联测试点
    description = Column(Text, default="")               # 缺陷描述（必填）
    zentao_url = Column(String(500), default="")         # 禅道链接
    status = Column(String(20), default="待修复")         # 待定位 / 待修复 / 已解决
    exec_id = Column(Integer, ForeignKey("test_executions.id"),
                     nullable=True, index=True)          # 关联的执行记录
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now)


class DefectDeletion(Base):
    """缺陷删除标记：删除缺陷不改执行记录，靠该标记避免自动同步又把它补建回来"""
    __tablename__ = "defect_deletions"
    id = Column(Integer, primary_key=True)
    exec_id = Column(Integer, ForeignKey("test_executions.id"),
                     nullable=True, index=True)
    description = Column(Text, default="")               # 被删除的缺陷描述
    deleted_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    deleted_at = Column(DateTime, default=datetime.now)


class Feedback(Base):
    """系统使用问题及优化反馈"""
    __tablename__ = "feedbacks"
    id = Column(Integer, primary_key=True)
    category = Column(String(30), default="使用问题")      # 使用问题 / 优化建议 / 其他
    content = Column(Text, default="")
    page_path = Column(String(200), default="")          # 反馈所在页面
    contact = Column(String(100), default="")            # 联系方式（选填）
    status = Column(String(20), default="待处理")         # 待处理 / 已处理
    reply = Column(Text, default="")                     # 管理员回复
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    replied_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    replied_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now)


class ReleaseArtifact(Base):
    """发布产物：发布版本包、测试报告、测试原始数据等文件"""
    __tablename__ = "release_artifacts"
    id = Column(Integer, primary_key=True)
    campaign_id = Column(Integer, ForeignKey("campaigns.id"), index=True)
    round_id = Column(Integer, ForeignKey("rounds.id"), nullable=True, index=True)
    category = Column(String(30), default="发布版本包")
    file_name = Column(String(255), default="")          # 原始文件名
    stored_name = Column(String(255), default="")        # 存储文件名
    size = Column(Integer, default=0)
    uploaded_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    uploaded_at = Column(DateTime, default=datetime.now)


class CampaignReport(Base):
    """转测任务总体测试报告：标记发布时自动生成，覆盖多轮迭代"""
    __tablename__ = "campaign_reports"
    id = Column(Integer, primary_key=True)
    campaign_id = Column(Integer, ForeignKey("campaigns.id"), index=True)
    title = Column(String(255), default="")
    file_name = Column(String(255), default="")          # 存储文件名
    generated_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    generated_at = Column(DateTime, default=datetime.now)


class ReleaseNoteDraft(Base):
    """版本发布说明草稿：每个转测任务一份，用户填写部分可反复编辑保存"""
    __tablename__ = "release_note_drafts"
    id = Column(Integer, primary_key=True)
    campaign_id = Column(Integer, ForeignKey("campaigns.id"), index=True)
    version_type = Column(String(20), default="正式版")
    release_scope = Column(String(200), default="")
    overview = Column(Text, default="")
    optimizations = Column(Text, default="")
    incompatibles = Column(Text, default="")
    known_issues = Column(Text, default="")
    upgrade_notes = Column(Text, default="")
    acquire_info = Column(Text, default="")
    support_info = Column(Text, default="")
    updated_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_at = Column(DateTime, default=datetime.now)


class ReleaseNote(Base):
    """生成的版本发布说明（Release Notes），落盘后可归档到发布产物"""
    __tablename__ = "release_notes"
    id = Column(Integer, primary_key=True)
    campaign_id = Column(Integer, ForeignKey("campaigns.id"), index=True)
    title = Column(String(255), default="")
    file_name = Column(String(255), default="")
    generated_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    generated_at = Column(DateTime, default=datetime.now)


class ExecutionAttachment(Base):
    """执行结果原始附件：支持一次多文件上传，每个附件一行；保存时自动重命名为「用例名称-结果证明_N.ext」"""
    __tablename__ = "execution_attachments"
    id = Column(Integer, primary_key=True)
    exec_id = Column(Integer, ForeignKey("test_executions.id"), index=True)
    file_name = Column(String(255), default="")         # 重命名后展示名（含「用例名称-结果证明_N.ext」）
    original_name = Column(String(255), default="")     # 用户原始文件名
    stored_name = Column(String(255), default="")        # 存储名（不带目录）
    size = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.now)


class AppSetting(Base):
    """系统键值配置：定时备份等全局设置"""
    __tablename__ = "app_settings"
    key = Column(String(50), primary_key=True)
    value = Column(Text, default="")
