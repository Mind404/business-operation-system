# 公共业务服务：可见性校验、迭代阶段计算、统计
from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from models import (User, Campaign, Round, RequirementItem, IterationRequirement,
                    TestPoint, TestCase, IterationCase, IterationCaseExclusion,
                    TestExecution, TransferOrder, TestReport, CaseReviewer,
                    Defect)
from soft_delete import active_requirements, active_points, active_cases

EXECUTED_RESULTS = ("pass", "fail", "blocked")


def campaign_query(db: Session, user: User):
    """可见性对所有登录用户放开：普通用户可见全部转测任务与迭代。
    修改权限仍由 require_campaign / require_iteration 按归属控制。"""
    return db.query(Campaign)


def require_non_guest(user: User) -> User:
    """拦截访客，允许管理员与研发人员。用于新建转测任务等场景。"""
    if user.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色不能执行此操作")
    return user


def require_campaign(db: Session, user: User, campaign_id: int,
                     editable: bool = False) -> Campaign:
    c = campaign_query(db, user).filter(Campaign.id == campaign_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="转测任务不存在")
    if editable:
        if user.role != "admin" and c.owner_id != user.id and c.created_by != user.id:
            raise HTTPException(status_code=403, detail="只有任务负责人可以修改")
        if c.status == "archived":
            raise HTTPException(status_code=403, detail="任务已归档，数据只读")
    return c


# 需求库 / 用例库的编辑角色：管理员与研发人员；访客只读
LIBRARY_EDITOR_ROLES = ("admin", "user")


def can_edit_library(user: User) -> bool:
    return user.role in LIBRARY_EDITOR_ROLES


def require_library(db: Session, user: User, campaign_id: int = None):
    """需求库（需求/测试点）与用例库的写操作（新增/编辑/导入/评审）：研发人员及以上可操作，
    不受任务归属限制；访客只读。
    删除/批量复制操作已分离到 require_admin（仅管理员可执行）。
    campaign_id 参数暂时保留（前端还会传），但函数内部不再依赖它。"""
    if not can_edit_library(user):
        raise HTTPException(status_code=403, detail="访客角色不能编辑需求库和用例库")


def require_iteration(db: Session, user: User, round_id: int,
                      editable: bool = False) -> Round:
    r = db.query(Round).filter(Round.id == round_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="迭代不存在")
    if r.campaign_id:
        c = campaign_query(db, user).filter(Campaign.id == r.campaign_id).first()
    else:
        c = None
    if not c and user.role != "admin":
        raise HTTPException(status_code=404, detail="迭代不存在")
    if editable:
        if c and c.status == "archived":
            raise HTTPException(status_code=403, detail="所属转测任务已归档，数据只读")
        if user.role != "admin" and r.created_by != user.id and (
                not c or (c.owner_id != user.id and c.created_by != user.id)):
            raise HTTPException(status_code=403, detail="只有任务负责人或迭代创建人可以修改")
    return r


# ---------------- 测试范围 ----------------

def new_feature_requirement_ids(db: Session, round_id: int) -> list:
    """转测单「新增设计」中勾选的需求 ID（自动范围）"""
    import json
    o = db.query(TransferOrder).filter(TransferOrder.round_id == round_id).first()
    if not o or not (o.new_feature_req_ids or "").strip():
        return []
    try:
        return [int(x) for x in json.loads(o.new_feature_req_ids)]
    except (ValueError, TypeError):
        return []


def basic_feature_requirement_ids(db: Session, round_id: int) -> list:
    """转测单「基线功能」中勾选的需求 ID（同样属于自动范围）"""
    import json
    o = db.query(TransferOrder).filter(TransferOrder.round_id == round_id).first()
    if not o or not (o.basic_feature_req_ids or "").strip():
        return []
    try:
        return [int(x) for x in json.loads(o.basic_feature_req_ids)]
    except (ValueError, TypeError):
        return []


def regression_defect_links(db: Session, r: Round) -> tuple:
    """转测单「回归缺陷」选中的缺陷所关联的需求 / 用例。
    转测单存的是缺陷描述文本，按描述匹配本任务缺陷库（含全局缺陷）；
    缺陷直接关联需求优先，只关联用例时回退取用例所属需求。
    返回 (需求ID集合, 用例ID集合)。"""
    import json
    o = db.query(TransferOrder).filter(TransferOrder.round_id == r.id).first()
    if not o or not (o.regression_defect_nos or "").strip():
        return set(), set()
    try:
        nos = [str(x).strip() for x in json.loads(o.regression_defect_nos)]
    except (ValueError, TypeError):
        return set(), set()
    nos = [x for x in nos if x]
    if not nos:
        return set(), set()
    rows = (db.query(Defect.requirement_id, Defect.case_id)
            .filter(Defect.description.in_(nos),
                    or_(Defect.campaign_id == r.campaign_id,
                        Defect.campaign_id.is_(None))).all())
    req_ids = {rid for rid, _ in rows if rid}
    case_ids = {cid for _, cid in rows if cid}
    if case_ids:
        point_req = {x[0]: x[1] for x in db.query(TestPoint.id, TestPoint.requirement_id)
                     .filter(active_points()).all()}
        for c in db.query(TestCase).filter(TestCase.id.in_(case_ids),
                                           active_cases()).all():
            rid = (c.requirement_id if c.requirement_id is not None
                   else point_req.get(c.test_point_id))
            if rid:
                req_ids.add(rid)
    return req_ids, case_ids


def scope_source_map(db: Session, r: Round) -> dict:
    """需求自动进入测试范围的原因：new_feature / baseline / defect。
    同一需求被多个来源指定时按 新增设计 > 基线功能 > 回归缺陷 的优先级展示。"""
    m = {}
    for i in new_feature_requirement_ids(db, r.id):
        m[i] = "new_feature"
    for i in basic_feature_requirement_ids(db, r.id):
        m.setdefault(i, "baseline")
    defect_reqs, _ = regression_defect_links(db, r)
    for i in defect_reqs:
        m.setdefault(i, "defect")
    return m


def scope_requirement_ids(db: Session, r: Round):
    """返回 (自动集合, 手动增补集合, 并集)。
    需求池不再限定 campaign：测试资产（需求 / 测试点 / 用例）在所有转测任务中共用。
    campaign_scope_requirement_ids（任务页 KPI）仍按 round 聚合需求并集，因此任务维度的
    需求统计口径保持不变，只是允许需求属于其他 campaign 时仍可被当前迭代引用。"""
    all_active = {x[0] for x in db.query(RequirementItem.id)
                  .filter(active_requirements()).all()}
    # 自动范围 = 转测单「新增设计」∪「基线功能」勾选的需求 ∪「回归缺陷」关联的需求
    auto = {i for i in new_feature_requirement_ids(db, r.id) if i in all_active}
    auto |= {i for i in basic_feature_requirement_ids(db, r.id) if i in all_active}
    defect_reqs, _ = regression_defect_links(db, r)
    auto |= defect_reqs & all_active
    manual = {x[0] for x in db.query(IterationRequirement.requirement_id)
              .filter(IterationRequirement.round_id == r.id).all()} & all_active
    return auto, manual, auto | manual


def excluded_case_ids(db: Session, r: Round) -> set:
    """迭代执行列表中被手动移出的单条用例 ID。
    移出用例仅隐藏本条用例，所属需求保留在测试范围，同需求下其他用例不受影响。"""
    return {x[0] for x in db.query(IterationCaseExclusion.case_id)
            .filter(IterationCaseExclusion.round_id == r.id).all()}


def scope_case_ids(db: Session, r: Round, scope_ids) -> set:
    """测试范围需求下自动关联的全部用例 ID（含直接关联需求、未关联测试点的用例），
    以及转测单「回归缺陷」直接关联的用例（覆盖未挂需求的历史孤用例）"""
    result = set()
    if scope_ids:
        point_ids = [x[0] for x in db.query(TestPoint.id)
                     .filter(TestPoint.requirement_id.in_(scope_ids),
                             active_points()).all()]
        conds = [TestCase.requirement_id.in_(scope_ids)]
        if point_ids:
            conds.append(TestCase.test_point_id.in_(point_ids))
        result |= {x[0] for x in db.query(TestCase.id)
                   .filter(or_(*conds), active_cases()).all()}
    _, defect_cases = regression_defect_links(db, r)
    if defect_cases:
        result |= {x[0] for x in db.query(TestCase.id)
                   .filter(TestCase.id.in_(defect_cases), active_cases()).all()}
    return result


def manual_case_ids(db: Session, r: Round, scope_ids=None) -> set:
    """本迭代有效的人工增补用例：用例仍存在，且其所属需求仍在测试范围内。
    需求移出范围或用例变成孤用例的历史残留记录不计入，避免范围集合失真。"""
    if scope_ids is None:
        _, _, scope_ids = scope_requirement_ids(db, r)
    raw = {x[0] for x in db.query(IterationCase.case_id)
           .filter(IterationCase.round_id == r.id).all()}
    if not raw:
        return set()
    point_req = {x[0]: x[1] for x in db.query(TestPoint.id, TestPoint.requirement_id)
                 .filter(active_points()).all()}
    valid = set()
    for c in db.query(TestCase).filter(TestCase.id.in_(raw),
                                       active_cases()).all():
        req_id = (c.requirement_id if c.requirement_id is not None
                  else point_req.get(c.test_point_id))
        if req_id and req_id in scope_ids:
            valid.add(c.id)
    return valid


def covered_requirement_ids(db: Session, round_id: int) -> list:
    r = db.query(Round).filter(Round.id == round_id).first()
    if not r:
        return []
    return sorted(scope_requirement_ids(db, r)[2])


def campaign_scope_requirement_ids(db: Session, campaign_id: int) -> set:
    """任务下全部迭代的测试范围并集（需求 ID 集合）"""
    rounds = db.query(Round).filter(Round.campaign_id == campaign_id).all()
    ids = set()
    for r in rounds:
        ids |= scope_requirement_ids(db, r)[2]
    return ids


def iteration_stats(db: Session, r: Round) -> dict:
    scope_ids = scope_requirement_ids(db, r)[2]
    point_count = (db.query(TestPoint)
                   .filter(TestPoint.requirement_id.in_(scope_ids),
                           active_points()).count()
                   if scope_ids else 0)
    excluded_ids = excluded_case_ids(db, r)
    case_ids = scope_case_ids(db, r, scope_ids) - excluded_ids
    case_count = len(case_ids)
    exec_q = (db.query(TestExecution)
              .join(TestCase, TestExecution.case_id == TestCase.id)
              .filter(TestExecution.round_id == r.id,
                      active_cases()))
    if case_ids:
        exec_q = exec_q.filter(TestExecution.case_id.in_(case_ids))
    else:
        exec_q = exec_q.filter(TestExecution.id < 0)
    # 已执行仅统计有效执行结果（pass/fail/blocked）；标记为 UNEXECUTED(notrun)
    # 的记录不计入已执行，避免拉低通过率
    exec_q = exec_q.filter(TestExecution.result.in_(EXECUTED_RESULTS))
    exec_count = exec_q.count()
    passed = exec_q.filter(TestExecution.result == "pass").count()
    failed = exec_q.filter(TestExecution.result == "fail").count()
    blocked = exec_q.filter(TestExecution.result == "blocked").count()
    reports = (db.query(TestReport).filter(TestReport.round_id == r.id)
               .order_by(TestReport.uploaded_at.desc(), TestReport.id.desc()).all())
    report_count = len(reports)
    latest_report = reports[0] if reports else None
    order = db.query(TransferOrder).filter(TransferOrder.round_id == r.id).first()

    checks = [
        order is not None,
        len(scope_ids) > 0,
        point_count > 0,
        case_count > 0,
        exec_count > 0 and report_count > 0,
    ]
    stage = 0
    for ok in checks:
        if not ok:
            break
        stage += 1

    return {
        "stage": stage, "stages": checks,
        "has_order": order is not None,
        "covered_requirement_count": len(scope_ids),
        "test_point_count": point_count,
        "case_count": case_count,
        "execution_count": exec_count,
        "pass_count": passed, "fail_count": failed, "blocked_count": blocked,
        # 未执行 = 范围内用例数 - 已执行数（含被标记为 UNEXECUTED 的用例）
        "notrun_count": max(case_count - exec_count, 0),
        "pass_rate": round(passed / exec_count * 100, 1) if exec_count else 0.0,
        "report_count": report_count,
        "report_title": latest_report.title if latest_report else "",
        "report_url": latest_report.url if latest_report else "",
        "report_at": str(latest_report.uploaded_at or "") if latest_report else "",
    }


def iteration_status(r: Round, stage: int) -> str:
    if r.is_release:
        return "已发布"
    if stage >= 5:
        return "已完成"
    if stage > 0:
        return "进行中"
    return "待开始"


def iteration_dict(db: Session, r: Round, creator_name: str = "") -> dict:
    st = iteration_stats(db, r)
    return {
        "id": r.id, "name": r.name, "version_no": r.version_no,
        "iteration_no": r.iteration_no, "is_release": bool(r.is_release),
        "status": iteration_status(r, st["stage"]),
        "start_date": r.start_date, "end_date": r.end_date,
        "created_at": str(r.created_at or ""), "creator": creator_name,
        **st,
    }


def campaign_iterations(db: Session, campaign_id: int) -> list:
    return (db.query(Round).filter(Round.campaign_id == campaign_id)
            .order_by(Round.iteration_no, Round.id).all())


def campaign_summary(db: Session, c: Campaign, sync: bool = True) -> dict:
    if sync:
        from defects import sync_execution_defects
        sync_execution_defects(db)
    rounds = campaign_iterations(db, c.id)
    owner = db.query(User).filter(User.id == c.owner_id).first()
    creator = db.query(User).filter(User.id == c.created_by).first()
    stats_by_id = {r.id: iteration_stats(db, r) for r in rounds}
    rounds_done = sum(1 for r in rounds if stats_by_id[r.id]["stage"] >= 5)
    release = next((r for r in rounds if r.is_release), None)
    release_stage = stats_by_id[release.id]["stage"] if release else 0
    current = next((r for r in rounds if stats_by_id[r.id]["stage"] < 5),
                   rounds[-1] if rounds else None)

    round_ids = [r.id for r in rounds]
    exec_q = (db.query(TestExecution)
              .join(TestCase, TestExecution.case_id == TestCase.id)
              .filter(TestExecution.round_id.in_(round_ids),
                      active_cases()) if round_ids else None)
    # 与 iteration_stats 同口径：仅统计有效执行结果，UNEXECUTED 不计入
    exec_total = (exec_q.filter(TestExecution.result.in_(EXECUTED_RESULTS)).count()
                  if exec_q is not None else 0)
    exec_pass = exec_q.filter(TestExecution.result == "pass").count() if exec_q is not None else 0
    bug_total = (db.query(Defect).filter(Defect.campaign_id == c.id).count()
                 if round_ids else 0)

    # 转测范围并集维度统计（任务下全部迭代范围的并集；任务页 KPI 使用）
    scope_ids = campaign_scope_requirement_ids(db, c.id)
    scope_point_total = (db.query(TestPoint)
                         .filter(TestPoint.requirement_id.in_(scope_ids),
                                 active_points()).count()
                         if scope_ids else 0)
    scope_case_ids_set = set()
    for r in rounds:
        scope_case_ids_set |= scope_case_ids(db, r, scope_requirement_ids(db, r)[2])
    scope_case_total = len(scope_case_ids_set)

    # 执行率 / 通过率按用例跨迭代去重：同一用例在多个迭代重复执行只计一次，
    # 取最新一条有效执行记录的结果，避免任务级比率超过 100%
    executed_case_count = 0
    passed_case_count = 0
    if round_ids and scope_case_ids_set:
        latest = {}
        for e in (db.query(TestExecution)
                  .filter(TestExecution.round_id.in_(round_ids),
                          TestExecution.case_id.in_(scope_case_ids_set),
                          TestExecution.result.in_(EXECUTED_RESULTS)).all()):
            key = (e.exec_date or "", e.id)
            if e.case_id not in latest or key > latest[e.case_id][0]:
                latest[e.case_id] = (key, e.result)
        executed_case_count = len(latest)
        passed_case_count = sum(1 for _, res in latest.values() if res == "pass")

    # 转测周期：本任务第一个迭代 start_date ~ 最后一个迭代 end_date
    period_start = None
    period_end = None
    for r in rounds:
        if r.start_date:
            period_start = r.start_date if period_start is None or r.start_date < period_start else period_start
        if r.end_date:
            period_end = r.end_date if period_end is None or r.end_date > period_end else period_end
    duration_days = None
    if period_start and period_end:
        try:
            from datetime import date as _d
            ps = period_start if isinstance(period_start, _d) else _d.fromisoformat(str(period_start))
            pe = period_end if isinstance(period_end, _d) else _d.fromisoformat(str(period_end))
            duration_days = (pe - ps).days + 1
        except Exception:
            duration_days = None

    return {
        "id": c.id, "name": c.name, "description": c.description,
        "target_version": c.target_version, "plan_release_date": c.plan_release_date,
        "status": c.status, "archived_at": str(c.archived_at or ""),
        "created_at": str(c.created_at or ""),
        "owner": owner.display_name if owner else "",
        "creator": creator.display_name if creator else "",
        "owner_id": c.owner_id, "created_by": c.created_by,
        "iterations_total": len(rounds), "iterations_done": rounds_done,
        "can_archive": bool(c.status == "active" and release and release_stage >= 5),
        "current_version": (current.version_no or current.name) if current else "",
        # 需求 / 用例资产为全库共享（campaign_id=0），任务维度按测试范围并集统计
        "requirement_count": len(scope_ids),
        "test_point_count": scope_point_total,
        "case_total": scope_case_total,
        "scope_requirement_count": len(scope_ids),
        "scope_point_count": scope_point_total, "scope_case_count": scope_case_total,
        "execution_total": exec_total, "execution_pass": exec_pass,
        "executed_case_count": executed_case_count,
        "passed_case_count": passed_case_count,
        "pass_rate": (round(passed_case_count / executed_case_count * 100, 1)
                      if executed_case_count else 0.0),
        "bug_total": bug_total,
        "release_version": (release.version_no or release.name) if release else "",
        "period_start": str(period_start) if period_start else "",
        "period_end": str(period_end) if period_end else "",
        "duration_days": duration_days,
    }
