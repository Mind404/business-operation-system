# 任务级测试资产：测试点、用例、标准模板导入、追溯矩阵
from datetime import datetime
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import and_, exists, func, or_
from sqlalchemy.orm import aliased, Session

from database import get_db
from models import (User, RequirementItem, TestPoint, TestCase, Campaign,
                    CaseReviewer, CaseReviewLog, next_code)
from security import get_current_user, require_admin
from services import (require_campaign, require_library,
                      campaign_scope_requirement_ids)
from soft_delete import (active_requirements, active_points, active_cases,
                         soft_delete_requirement, soft_delete_point, soft_delete_case,
                         restore_requirement, restore_point, restore_case,
                         purge_requirement, purge_point, purge_case,
                         case_executions_count, point_executions_count)
import excel_parser as xp

router = APIRouter(prefix="/api/campaigns", tags=["quality"])

library_router = APIRouter(prefix="/api/library", tags=["library"])


def _orphan_condition():
    """孤用例判定：关联测试点已删除/不存在/不属于用例自身任务；
    或未关联测试点且关联需求已删除/不存在/不属于用例自身任务（含从未关联）。
    campaign_id=0 的全库用例允许跨任务引用，仅按全库有效性判定。"""
    pt = aliased(TestPoint)
    has_valid_point = exists().where(and_(
        pt.id == TestCase.test_point_id,
        pt.deleted_at.is_(None),
        or_(TestCase.campaign_id == 0,
            pt.campaign_id == TestCase.campaign_id)))
    rq = aliased(RequirementItem)
    has_valid_req = exists().where(and_(
        rq.id == TestCase.requirement_id,
        rq.deleted_at.is_(None),
        or_(TestCase.campaign_id == 0,
            rq.campaign_id == TestCase.campaign_id)))
    return or_(TestCase.test_point_id.isnot(None) & ~has_valid_point,
               TestCase.test_point_id.is_(None) & ~has_valid_req)


def _campaign_scope_assets(db: Session, campaign_id: int):
    """任务级页面关联的总库资产范围：任务下全部迭代测试范围并集
    （转测单新增设计 / 基线功能 / 回归缺陷关联的需求 + 迭代手动增补的需求）。
    总库模式下增补到迭代的需求/用例归属 campaign_id=0，任务级接口
    不得仅按 campaign_id == 任务id 过滤，需按范围并集关联进来。
    返回 (需求ID集, 其下测试点ID集)"""
    scope_req_ids = campaign_scope_requirement_ids(db, campaign_id)
    scope_point_ids = set()
    if scope_req_ids:
        scope_point_ids = {x[0] for x in db.query(TestPoint.id)
                           .filter(TestPoint.requirement_id.in_(scope_req_ids),
                                   active_points()).all()}
    return scope_req_ids, scope_point_ids


def _case_keyword_condition(db: Session, keyword: str):
    """用例关键字筛选：按需求标题 / 测试点标题 / 用例标题模糊匹配。
    用例编号、步骤、预期不再参与匹配；用例的所属需求取直接关联，
    未直接关联时通过测试点间接关联，两种路径均参与匹配。"""
    kw = f"%{keyword}%"
    req_ids = [r[0] for r in db.query(RequirementItem.id)
               .filter(RequirementItem.title.like(kw),
                       active_requirements()).all()]
    point_conds = [TestPoint.title.like(kw)]
    if req_ids:
        point_conds.append(TestPoint.requirement_id.in_(req_ids))
    point_ids = [p[0] for p in db.query(TestPoint.id)
                 .filter(active_points(), or_(*point_conds)).all()]
    conds = [TestCase.title.like(kw)]
    if req_ids:
        conds.append(TestCase.requirement_id.in_(req_ids))
    if point_ids:
        conds.append(TestCase.test_point_id.in_(point_ids))
    return or_(*conds)


@library_router.get("/requirements")
def list_all_requirements(user: User = Depends(get_current_user),
                          db: Session = Depends(get_db)):
    """全库需求列表（跨 campaign 共用，供转测单 selector 使用）"""
    reqs = db.query(RequirementItem).filter(active_requirements()) \
        .order_by(RequirementItem.id).all()
    return [{
        "id": r.id, "code": r.code, "title": r.title,
        "source": r.source, "priority": r.priority,
        "system_type": r.system_type or "",
        "campaign_id": r.campaign_id,
    } for r in reqs]


@library_router.get("/test-points")
def list_all_test_points(requirement_id: int = None,
                         user: User = Depends(get_current_user),
                         db: Session = Depends(get_db)):
    """全库测试点列表（跨 campaign 共用，供转测单 selector 使用）"""
    q = db.query(TestPoint).filter(active_points())
    if requirement_id:
        q = q.filter(TestPoint.requirement_id == requirement_id)
    points = q.order_by(TestPoint.id).all()
    # 预计算每个测试点的用例数
    pid_cnt = dict(db.query(TestCase.test_point_id, func.count(TestCase.id))
                   .filter(TestCase.deleted_at.is_(None), TestCase.test_point_id.in_([p.id for p in points]))
                   .group_by(TestCase.test_point_id).all())
    return [{
        "id": p.id, "code": p.code, "title": p.title,
        "requirement_id": p.requirement_id,
        "campaign_id": p.campaign_id,
        "case_count": pid_cnt.get(p.id, 0),
    } for p in points]


@library_router.get("/req-points")
def list_all_req_points(source: str = None,
                        priority: str = None,
                        req_type: str = None,
                        system_type: str = None,
                        keyword: str = None,
                        module: str = None,
                        developer: str = None,
                        tester: str = None,
                        user: User = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    """全库需求×测试点联表（跨 campaign 共用，支持需求类别、体制类型等筛选）"""
    req_q = db.query(RequirementItem).filter(active_requirements())
    if source:
        req_q = req_q.filter(RequirementItem.source == source)
    if priority:
        req_q = req_q.filter(RequirementItem.priority == priority)
    if req_type:
        req_q = req_q.filter(RequirementItem.req_type == req_type)
    if system_type:
        req_q = req_q.filter(RequirementItem.system_type == system_type)
    if keyword:
        req_q = req_q.filter(RequirementItem.title.contains(keyword))
    if module:
        req_q = req_q.filter(RequirementItem.module == module)
    if developer:
        req_q = req_q.filter(RequirementItem.developer == developer)
    if tester:
        req_q = req_q.filter(RequirementItem.tester == tester)
    reqs = req_q.order_by(RequirementItem.id).all()
    req_ids = [r.id for r in reqs]
    points = db.query(TestPoint).filter(
        TestPoint.requirement_id.in_(req_ids) if req_ids else TestPoint.id < 0,
        active_points()).order_by(TestPoint.id).all()
    points_by_req = {}
    for p in points:
        points_by_req.setdefault(p.requirement_id, []).append(p)
    rows = []
    for r in reqs:
        plist = points_by_req.get(r.id) or [None]
        for p in plist:
            rows.append({
                "req_id": r.id, "req_code": r.code, "req_title": r.title,
                "req_description": r.description, "req_module": r.module,
                "req_priority": r.priority, "req_type": r.req_type,
                "req_source": r.source, "system_type": r.system_type or "",
                "req_acceptance": r.acceptance,
                "developer": r.developer, "tester": r.tester,
                "point_id": p.id if p else None,
                "point_code": p.code if p else "",
                "point_title": p.title if p else "",
                "design_method": p.design_method if p else "",
                "point_expected": p.expected if p else "",
            })
    return rows


@library_router.get("/test-cases")
def list_all_test_cases(test_point_id: int = None,
                        module: str = None, case_type: str = None,
                        priority: str = None, keyword: str = None,
                        test_env: str = None, review_status: str = None,
                        requirement_id: int = None,
                        orphan: bool = False,
                        user: User = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    """全库用例列表（跨 campaign 共用）"""
    q = db.query(TestCase).filter(active_cases())
    if test_point_id:
        q = q.filter(TestCase.test_point_id == test_point_id)
    if module:
        q = q.filter(TestCase.module == module)
    if case_type:
        q = q.filter(TestCase.case_type == case_type)
    if priority:
        q = q.filter(TestCase.priority == priority)
    if test_env:
        q = q.filter(TestCase.test_env == test_env)
    if review_status:
        q = q.filter(func.coalesce(TestCase.review_status, "draft") == review_status)
    if requirement_id:
        point_ids = [x[0] for x in db.query(TestPoint.id)
                     .filter(TestPoint.requirement_id == requirement_id,
                             active_points()).all()]
        conds = [TestCase.requirement_id == requirement_id]
        if point_ids:
            conds.append(TestCase.test_point_id.in_(point_ids))
        q = q.filter(or_(*conds))
    if keyword:
        q = q.filter(_case_keyword_condition(db, keyword))
    if orphan:
        q = q.filter(_orphan_condition())
    cases = q.order_by(TestCase.id).all()

    point_map = {p.id: p for p in db.query(TestPoint).filter(active_points()).all()}
    req_map = {r.id: r for r in db.query(RequirementItem).filter(
        active_requirements()).all()}
    case_ids = [x.id for x in cases]
    reviewers_by_case = {}
    if case_ids:
        user_map = {u.id: u for u in db.query(User).all()}
        for cr in db.query(CaseReviewer).filter(
                CaseReviewer.case_id.in_(case_ids)).all():
            reviewers_by_case.setdefault(cr.case_id, []).append({
                "reviewer_id": cr.reviewer_id,
                "display_name": user_map[cr.reviewer_id].display_name
                    if cr.reviewer_id in user_map else "",
                "decision": cr.decision,
                "remark": cr.remark or "",
                "reviewed_at": str(cr.reviewed_at) if cr.reviewed_at else "",
            })
    return [{
        "id": x.id, "code": x.code, "ref_code": x.ref_code or "",
        "title": x.title, "priority": x.priority,
        "case_type": x.case_type, "test_env": x.test_env, "module": x.module,
        "precondition": x.precondition, "steps": x.steps, "expected": x.expected,
        "requirement_id": (
            x.requirement_id if x.requirement_id is not None
            else (point_map[x.test_point_id].requirement_id
                  if x.test_point_id in point_map else None)),
        "test_point_id": x.test_point_id,
        "test_point_code": point_map[x.test_point_id].code if x.test_point_id in point_map else "",
        "test_point_title": point_map[x.test_point_id].title if x.test_point_id in point_map else "",
        "requirement_code": (req_map[_case_req_id(x, point_map)].code
                             if _case_req_id(x, point_map) in req_map else ""),
        "requirement_title": (req_map[_case_req_id(x, point_map)].title
                              if _case_req_id(x, point_map) in req_map else ""),
        "review_status": x.review_status or "draft",
        "final_reviewed_at": str(x.final_reviewed_at) if x.final_reviewed_at else "",
        "reviewers": reviewers_by_case.get(x.id, []),
    } for x in cases]


@library_router.get("/trace")
def list_all_trace(user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    """全库追溯矩阵（跨 campaign 共用，不包含迭代覆盖勾选）"""
    reqs = (db.query(RequirementItem)
            .filter(active_requirements())
            .order_by(RequirementItem.id).all())
    points = (db.query(TestPoint)
              .filter(TestPoint.requirement_id.in_([r.id for r in reqs]),
                      active_points())
              .order_by(TestPoint.id).all())
    cases = (db.query(TestCase)
             .filter(TestCase.test_point_id.in_([p.id for p in points]),
                     active_cases())
             .order_by(TestCase.id).all())
    cases_by_point = {}
    for x in cases:
        cases_by_point.setdefault(x.test_point_id, []).append(x)
    points_by_req = {}
    for p in points:
        points_by_req.setdefault(p.requirement_id, []).append(p)
    return [{
        "id": r.id, "code": r.code, "title": r.title, "priority": r.priority,
        "module": r.module, "developer": r.developer, "tester": r.tester,
        "points": [{
            "id": p.id, "code": p.code, "title": p.title,
            "cases": [{
                "id": c.id, "code": c.code, "title": c.title,
                "priority": c.priority, "case_type": c.case_type,
            } for c in cases_by_point.get(p.id, [])],
        } for p in points_by_req.get(r.id, [])],
    } for r in reqs]

# 测试方法固定选项（与前端下拉一致）；历史数据中的旧值在编辑保存时需改为选项之一
DESIGN_METHODS = ("等价类+边界值", "判定表+因果图", "正交试验法", "场景法",
                  "错误推测", "探索性测试")


class TestPointIn(BaseModel):
    requirement_id: int
    title: str
    design_method: str = ""
    expected: str = ""


class TestPointUpdate(BaseModel):
    requirement_id: Optional[int] = None
    title: Optional[str] = None
    design_method: Optional[str] = None
    expected: Optional[str] = None


class TestCaseIn(BaseModel):
    code: str = ""                     # 忽略，编号由系统自动生成
    title: str
    requirement_id: Optional[int] = None   # 非必填
    test_point_id: Optional[int] = None    # 非必填
    ref_code: str = ""                 # 第三方测试用例编号（可选，用于报告导入匹配）
    priority: str = ""                 # 必选，无默认值
    case_type: str = ""                # 必选（手动 / 自动化）
    test_env: str = ""                 # 必选（内场 / 外场）
    module: str = ""                   # 已废弃字段，兼容存量导入
    precondition: str = ""
    steps: str = ""
    expected: str = ""


class TestCaseUpdate(BaseModel):
    title: Optional[str] = None
    requirement_id: Optional[int] = None
    test_point_id: Optional[int] = None
    ref_code: Optional[str] = None
    priority: Optional[str] = None
    case_type: Optional[str] = None
    test_env: Optional[str] = None
    precondition: Optional[str] = None
    steps: Optional[str] = None
    expected: Optional[str] = None


# 用例字段固定选项（前端下拉与后端校验保持一致）
CASE_PRIORITIES = ("高", "中", "低")
CASE_TYPES = ("手动", "自动化")
TEST_ENVS = ("内场", "外场")


# ---------------- 测试点 ----------------

@router.get("/{campaign_id}/test-points")
def list_test_points(campaign_id: int, requirement_id: int = None,
                     user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id)
    scope_ids, _ = _campaign_scope_assets(db, c.id)
    # 可见测试点 = 任务自有测试点 ∪ 范围并集内需求关联的总库测试点
    p_conds = [TestPoint.campaign_id == c.id]
    if scope_ids:
        p_conds.append(TestPoint.requirement_id.in_(scope_ids))
    q = db.query(TestPoint).filter(active_points(), or_(*p_conds))
    if requirement_id:
        q = q.filter(TestPoint.requirement_id == requirement_id)
    points = q.order_by(TestPoint.id).all()

    req_map = {r.id: r for r in db.query(RequirementItem)
               .filter(active_requirements()).all()}
    case_conds = [TestCase.campaign_id == c.id]
    if scope_ids:
        case_conds.append(TestCase.requirement_id.in_(scope_ids))
    case_counts = dict(db.query(TestCase.test_point_id, func.count())
                       .filter(active_cases(), or_(*case_conds))
                       .group_by(TestCase.test_point_id).all())
    return [{
        "id": p.id, "code": p.code, "title": p.title,
        "design_method": p.design_method, "expected": p.expected,
        "requirement_id": p.requirement_id,
        "requirement_code": req_map[p.requirement_id].code if p.requirement_id in req_map else "",
        "requirement_title": req_map[p.requirement_id].title if p.requirement_id in req_map else "",
        "case_count": case_counts.get(p.id, 0),
    } for p in points]


@router.get("/{campaign_id}/req-points")
def list_req_points(campaign_id: int, scoped: bool = False,
                    user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    """需求×测试点联表：一行 = 一个测试点；无测试点的需求也占一行（测试点列为空）。
    scoped=True 时仅返回任务下全部迭代测试范围并集内的需求"""
    c = require_campaign(db, user, campaign_id)
    scope_ids, _ = _campaign_scope_assets(db, c.id)
    # 可见需求 = 任务自有需求 ∪ 迭代测试范围并集内的总库需求（含手动增补）
    req_conds = [RequirementItem.campaign_id == c.id]
    if scope_ids:
        req_conds.append(RequirementItem.id.in_(scope_ids))
    req_q = db.query(RequirementItem).filter(active_requirements(),
                                             or_(*req_conds))
    if scoped:
        req_q = req_q.filter(RequirementItem.id.in_(scope_ids)) if scope_ids \
            else req_q.filter(RequirementItem.id < 0)
    reqs = req_q.order_by(RequirementItem.id).all()
    point_conds = [TestPoint.campaign_id == c.id]
    if scope_ids:
        point_conds.append(TestPoint.requirement_id.in_(scope_ids))
    points = db.query(TestPoint).filter(active_points(),
                                        or_(*point_conds)) \
        .order_by(TestPoint.id).all()
    points_by_req = {}
    for p in points:
        points_by_req.setdefault(p.requirement_id, []).append(p)
    rows = []
    for r in reqs:
        plist = points_by_req.get(r.id) or [None]
        for p in plist:
            rows.append({
                "req_id": r.id, "req_code": r.code, "req_title": r.title,
                "req_description": r.description, "req_module": r.module,
                "req_priority": r.priority, "req_type": r.req_type,
                "req_source": r.source, "system_type": r.system_type or "",
                "req_acceptance": r.acceptance,
                "developer": r.developer,
                "tester": r.tester,
                "point_id": p.id if p else None,
                "point_code": p.code if p else "",
                "point_title": p.title if p else "",
                "design_method": p.design_method if p else "",
                "point_expected": p.expected if p else "",
            })
    return rows


@router.get("/{campaign_id}/req-points/export")
def export_req_points(campaign_id: int, user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    """需求分析数据导出：一行一个测试点，无测试点的需求也占一行；列序与页面表头一致"""
    c = require_campaign(db, user, campaign_id)
    rows = list_req_points(campaign_id, user=user, db=db)
    data = [[r["req_code"], r["req_title"], r["req_description"], r["req_acceptance"],
             r["req_priority"], r["req_type"], r["req_source"], r["system_type"],
             r["req_module"], r["developer"],
             r["tester"], r["point_code"], r["point_title"], r["design_method"]]
            for r in rows]
    content = xp.build_sheet(xp.REQ_POINT_COLUMNS, data, "需求与测试点")
    fname = quote(f"需求与测试点_{c.name}.xlsx")
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"},
    )


@library_router.get("/req-points/export")
def export_all_req_points(user: User = Depends(get_current_user),
                          db: Session = Depends(get_db)):
    """全库需求分析导出（测试资产总库模式使用，跨任务共用）"""
    reqs = db.query(RequirementItem).filter(active_requirements()).order_by(RequirementItem.id).all()
    points = db.query(TestPoint).filter(active_points()).order_by(TestPoint.id).all()
    points_by_req = {}
    for p in points:
        points_by_req.setdefault(p.requirement_id, []).append(p)
    rows = []
    for r in reqs:
        plist = points_by_req.get(r.id) or [None]
        for p in plist:
            rows.append({
                "req_code": r.code, "req_title": r.title,
                "req_description": r.description, "req_acceptance": r.acceptance,
                "req_priority": r.priority, "req_type": r.req_type, "req_source": r.source,
                "system_type": r.system_type or "",
                "req_module": r.module, "developer": r.developer, "tester": r.tester,
                "point_code": p.code if p else "",
                "point_title": p.title if p else "",
                "design_method": p.design_method if p else "",
            })
    data = [[r["req_code"], r["req_title"], r["req_description"], r["req_acceptance"],
             r["req_priority"], r["req_type"], r["req_source"], r["system_type"],
             r["req_module"], r["developer"],
             r["tester"], r["point_code"], r["point_title"], r["design_method"]]
            for r in rows]
    content = xp.build_sheet(xp.REQ_POINT_COLUMNS, data, "需求与测试点")
    fname = quote("全库需求与测试点.xlsx")
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"},
    )


@router.post("/{campaign_id}/test-points")
def create_test_point(campaign_id: int, data: TestPointIn,
                      user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    require_library(db, user, campaign_id)
    req = db.query(RequirementItem).filter(
        RequirementItem.id == data.requirement_id, active_requirements()).first()
    if not req:
        raise HTTPException(status_code=400, detail="关联需求不存在")
    if not data.title.strip():
        raise HTTPException(status_code=400, detail="测试点标题不能为空")
    if data.design_method and data.design_method not in DESIGN_METHODS:
        raise HTTPException(
            status_code=400,
            detail="测试方法必须从下拉选项中选择：" + "、".join(DESIGN_METHODS))
    # 测试点编号由系统自动生成（全库递增），忽略请求中的人工编号
    code = next_code(db, TestPoint, campaign_id, "TP")
    p = TestPoint(campaign_id=0, code=code, requirement_id=req.id,
                  title=data.title.strip(), design_method=data.design_method,
                  expected=data.expected)
    db.add(p)
    db.commit()
    return {"id": p.id}


@router.put("/{campaign_id}/test-points/{point_id}")
def update_test_point(campaign_id: int, point_id: int, data: TestPointUpdate,
                      user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    require_library(db, user, campaign_id)
    p = db.query(TestPoint).filter(TestPoint.id == point_id,
                                   active_points()).first()
    if not p:
        raise HTTPException(status_code=404, detail="测试点不存在")
    if data.requirement_id is not None:
        req = db.query(RequirementItem).filter(
            RequirementItem.id == data.requirement_id,
            active_requirements()).first()
        if not req:
            raise HTTPException(status_code=400, detail="关联需求不存在")
        p.requirement_id = req.id
    # 测试点编号为系统生成，创建后不可修改
    # 测试方法仅在发生变更时校验（历史旧值未改动时允许原样保存其他字段）
    if (data.design_method is not None and data.design_method != p.design_method
            and data.design_method and data.design_method not in DESIGN_METHODS):
        raise HTTPException(
            status_code=400,
            detail="测试方法必须从下拉选项中选择：" + "、".join(DESIGN_METHODS))
    for field in ("title", "design_method", "expected"):
        value = getattr(data, field)
        if value is not None:
            setattr(p, field, value.strip() if field in ("title", "design_method") else value)
    if not p.title.strip():
        raise HTTPException(status_code=400, detail="测试点标题不能为空")
    p.updated_at = datetime.now()
    db.commit()
    return {"ok": True}


@router.delete("/{campaign_id}/test-points/{point_id}")
def delete_test_point(campaign_id: int, point_id: int,
                      user: User = Depends(require_admin),
                      db: Session = Depends(get_db)):
    p = db.query(TestPoint).filter(TestPoint.id == point_id,
                                   active_points()).first()
    if not p:
        raise HTTPException(status_code=404, detail="测试点不存在")
    req = db.query(RequirementItem).filter(
        RequirementItem.id == p.requirement_id,
        active_requirements()).first()
    result = soft_delete_point(db, p, user.id)
    # 该测试点是需求下最后一个测试点时，需求一并移入回收站；
    # 仅删除需求与测试点，关联用例保留为孤用例
    if req:
        remaining = db.query(TestPoint).filter(
            TestPoint.requirement_id == req.id,
            TestPoint.id != p.id,
            active_points()).count()
        if remaining == 0:
            req_result = soft_delete_requirement(db, req, user.id)
            result["requirements"] = req_result["requirements"]
    db.commit()
    return {"ok": True, "recycled": result}


# ---------------- 用例 ----------------

def _case_req_id(case: TestCase, point_map: dict):
    """用例所属需求：优先取用例自身关联需求，历史数据回退到测试点所属需求"""
    point = point_map.get(case.test_point_id)
    if case.requirement_id is not None:
        return case.requirement_id
    return point.requirement_id if point else None


@router.get("/{campaign_id}/test-cases")
def list_test_cases(campaign_id: int, test_point_id: int = None,
                    module: str = None, case_type: str = None,
                    priority: str = None, keyword: str = None,
                    test_env: str = None, review_status: str = None,
                    scoped: bool = False, orphan: bool = False,
                    user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id)
    scope_ids, scope_point_ids = _campaign_scope_assets(db, c.id)
    # 可见用例 = 任务自有用例 ∪ 范围并集内需求关联的总库用例（直接关联或经测试点）
    asset_conds = [TestCase.campaign_id == c.id]
    if scope_ids:
        asset_conds.append(TestCase.requirement_id.in_(scope_ids))
    if scope_point_ids:
        asset_conds.append(TestCase.test_point_id.in_(scope_point_ids))
    q = db.query(TestCase).filter(active_cases(), or_(*asset_conds))
    if scoped and not orphan:
        # 用例跟随需求：仅返回范围内需求关联的用例（任务自有或总库范围内）
        if scope_ids:
            follow_conds = [TestCase.requirement_id.in_(scope_ids)]
            if scope_point_ids:
                follow_conds.append(TestCase.test_point_id.in_(scope_point_ids))
            q = q.filter(or_(*follow_conds))
        else:
            q = q.filter(TestCase.id < 0)
    if test_point_id:
        q = q.filter(TestCase.test_point_id == test_point_id)
    if module:
        q = q.filter(TestCase.module == module)
    if case_type:
        q = q.filter(TestCase.case_type == case_type)
    if priority:
        q = q.filter(TestCase.priority == priority)
    if test_env:
        q = q.filter(TestCase.test_env == test_env)
    if review_status:
        q = q.filter(func.coalesce(TestCase.review_status, "draft") == review_status)
    if keyword:
        q = q.filter(_case_keyword_condition(db, keyword))
    if orphan:
        # 孤用例：关联测试点或关联需求均不存在/已删除/不属于用例自身任务（含从未关联）
        q = q.filter(_orphan_condition())
    cases = q.order_by(TestCase.id).all()

    point_map = {p.id: p for p in db.query(TestPoint).filter(
        TestPoint.campaign_id == c.id, active_points()).all()}
    req_map = {r.id: r for r in db.query(RequirementItem).filter(
        RequirementItem.campaign_id == c.id, active_requirements()).all()}
    case_ids = [x.id for x in cases]
    reviewers_by_case = {}
    if case_ids:
        user_map = {u.id: u for u in db.query(User).all()}
        for cr in db.query(CaseReviewer).filter(
                CaseReviewer.case_id.in_(case_ids)).all():
            reviewers_by_case.setdefault(cr.case_id, []).append({
                "reviewer_id": cr.reviewer_id,
                "display_name": user_map[cr.reviewer_id].display_name
                    if cr.reviewer_id in user_map else "",
                "decision": cr.decision,
                "remark": cr.remark or "",
                "reviewed_at": str(cr.reviewed_at) if cr.reviewed_at else "",
            })
    return [{
        "id": x.id, "code": x.code, "ref_code": x.ref_code or "",
        "title": x.title, "priority": x.priority,
        "case_type": x.case_type, "test_env": x.test_env, "module": x.module,
        "precondition": x.precondition, "steps": x.steps, "expected": x.expected,
        "requirement_id": (
            x.requirement_id if x.requirement_id is not None
            else (point_map[x.test_point_id].requirement_id
                  if x.test_point_id in point_map else None)),
        "test_point_id": x.test_point_id,
        "test_point_code": point_map[x.test_point_id].code if x.test_point_id in point_map else "",
        "test_point_title": point_map[x.test_point_id].title if x.test_point_id in point_map else "",
        "requirement_code": (req_map[_case_req_id(x, point_map)].code
                             if _case_req_id(x, point_map) in req_map else ""),
        "requirement_title": (req_map[_case_req_id(x, point_map)].title
                              if _case_req_id(x, point_map) in req_map else ""),
        "review_status": x.review_status or "draft",
        "final_reviewed_at": str(x.final_reviewed_at) if x.final_reviewed_at else "",
        "reviewers": reviewers_by_case.get(x.id, []),
    } for x in cases]


@router.get("/{campaign_id}/test-cases/export")
def export_test_cases(campaign_id: int, user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    """用例设计数据导出：全部用例（不受列表筛选影响），列序与页面表头一致"""
    c = require_campaign(db, user, campaign_id)
    cases = db.query(TestCase).filter(
        TestCase.campaign_id == c.id, active_cases()).order_by(TestCase.id).all()
    point_map = {p.id: p for p in db.query(TestPoint).filter(
        TestPoint.campaign_id == c.id, active_points()).all()}
    req_map = {r.id: r for r in db.query(RequirementItem).filter(
        RequirementItem.campaign_id == c.id, active_requirements()).all()}
    data = [[x.code, x.title,
             req_map[_case_req_id(x, point_map)].title
             if _case_req_id(x, point_map) in req_map else "",
             point_map[x.test_point_id].title if x.test_point_id in point_map else "",
             x.priority, x.case_type, x.test_env, x.precondition, x.steps, x.expected]
            for x in cases]
    content = xp.build_sheet(xp.CASE_COLUMNS, data, "用例设计")
    fname = quote(f"用例设计_{c.name}.xlsx")
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"},
    )


@library_router.get("/test-cases/export")
def export_all_test_cases(user: User = Depends(get_current_user),
                          db: Session = Depends(get_db)):
    """全库用例设计导出（测试资产总库模式使用，跨任务共用）"""
    cases = db.query(TestCase).filter(active_cases()).order_by(TestCase.id).all()
    point_map = {p.id: p for p in db.query(TestPoint).filter(active_points()).all()}
    req_map = {r.id: r for r in db.query(RequirementItem).filter(active_requirements()).all()}
    data = [[x.code, x.title,
             req_map[_case_req_id(x, point_map)].title
             if _case_req_id(x, point_map) in req_map else "",
             point_map[x.test_point_id].title if x.test_point_id in point_map else "",
             x.priority, x.case_type, x.test_env, x.precondition, x.steps, x.expected]
            for x in cases]
    content = xp.build_sheet(xp.CASE_COLUMNS, data, "用例设计")
    fname = quote("全库用例设计.xlsx")
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"},
    )


@router.post("/{campaign_id}/test-cases")
def create_test_case(campaign_id: int, data: TestCaseIn,
                     user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    require_library(db, user, campaign_id)
    if not data.title.strip():
        raise HTTPException(status_code=400, detail="用例标题不能为空")
    if data.priority.strip() not in CASE_PRIORITIES:
        raise HTTPException(status_code=400, detail="请选择优先级（高/中/低）")
    case_type = data.case_type.strip()
    if case_type not in CASE_TYPES:
        raise HTTPException(status_code=400, detail="用例类型必须为：手动 / 自动化")
    test_env = data.test_env.strip()
    if test_env not in TEST_ENVS:
        raise HTTPException(status_code=400, detail="测试环境必须为：内场 / 外场")
    # 关联需求 / 关联测试点均为非必填；同时填写时测试点需属于所选需求
    point = None
    if data.test_point_id is not None:
        point = db.query(TestPoint).filter(
            TestPoint.id == data.test_point_id,
            active_points()).first()
        if not point:
            raise HTTPException(status_code=400, detail="关联测试点不存在")
    req = None
    if data.requirement_id is not None:
        req = db.query(RequirementItem).filter(
            RequirementItem.id == data.requirement_id,
            active_requirements()).first()
        if not req:
            raise HTTPException(status_code=400, detail="关联需求不存在")
    if point and req and point.requirement_id != req.id:
        raise HTTPException(status_code=400, detail="关联测试点不属于所选需求")
    requirement_id = req.id if req else (point.requirement_id if point else None)
    # 用例编号由系统自动生成（全库递增），忽略请求中的人工编号
    code = next_code(db, TestCase, campaign_id, "TC")
    x = TestCase(campaign_id=0, code=code, title=data.title.strip(),
                 requirement_id=requirement_id,
                 test_point_id=point.id if point else None,
                 ref_code=data.ref_code.strip() if data.ref_code else "",
                 priority=data.priority.strip(),
                 case_type=case_type, test_env=test_env,
                 module=data.module,
                 precondition=data.precondition, steps=data.steps,
                 expected=data.expected or (point.expected if point else ""))
    db.add(x)
    db.commit()
    return {"id": x.id}


@router.put("/{campaign_id}/test-cases/{case_id}")
def update_test_case(campaign_id: int, case_id: int, data: TestCaseUpdate,
                     user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    require_library(db, user, campaign_id)
    x = db.query(TestCase).filter(TestCase.id == case_id,
                                  active_cases()).first()
    if not x:
        raise HTTPException(status_code=404, detail="用例不存在")
    zeroable = data.model_fields_set
    # 关联需求 / 关联测试点均允许显式置空
    point = None
    if "test_point_id" in zeroable and data.test_point_id is not None:
        point = db.query(TestPoint).filter(
            TestPoint.id == data.test_point_id,
            active_points()).first()
        if not point:
            raise HTTPException(status_code=400, detail="关联测试点不存在")
    if "requirement_id" in zeroable and data.requirement_id is not None:
        exists = db.query(RequirementItem.id).filter(
            RequirementItem.id == data.requirement_id,
            active_requirements()).first()
        if not exists:
            raise HTTPException(status_code=400, detail="关联需求不存在")
    new_point_id = data.test_point_id if "test_point_id" in zeroable else x.test_point_id
    new_req_id = data.requirement_id if "requirement_id" in zeroable else x.requirement_id
    if new_point_id is not None:
        point = point or db.query(TestPoint).filter(
            TestPoint.id == new_point_id,
            active_points()).first()
        if point is None:
            raise HTTPException(status_code=400, detail="关联测试点不存在")
        if new_req_id is not None and point.requirement_id != new_req_id:
            raise HTTPException(status_code=400, detail="关联测试点不属于所选需求")
        if "requirement_id" not in zeroable:
            new_req_id = point.requirement_id
    # 用例编号为系统生成，创建后不可修改（Update 模型已无 code 字段）
    # 固定选项字段仅在发生变更时校验；历史旧值未改动时可正常保存
    if (data.priority is not None and data.priority.strip() != x.priority
            and data.priority.strip() not in CASE_PRIORITIES):
        raise HTTPException(status_code=400, detail="请选择优先级（高/中/低）")
    if (data.case_type is not None and data.case_type.strip() != x.case_type
            and data.case_type.strip() not in CASE_TYPES):
        raise HTTPException(status_code=400, detail="用例类型必须为：手动 / 自动化")
    if (data.test_env is not None and data.test_env.strip() != x.test_env
            and data.test_env.strip() not in TEST_ENVS):
        raise HTTPException(status_code=400, detail="测试环境必须为：内场 / 外场")
    x.requirement_id = new_req_id
    x.test_point_id = new_point_id
    for field in ("title", "priority", "case_type", "test_env", "ref_code"):
        value = getattr(data, field)
        if value is not None:
            setattr(x, field, value.strip())
    for field in ("precondition", "steps", "expected"):
        value = getattr(data, field)
        if value is not None:
            setattr(x, field, value)
    if not x.title.strip():
        raise HTTPException(status_code=400, detail="用例标题不能为空")
    x.updated_at = datetime.now()
    db.commit()
    return {"ok": True}


@router.delete("/{campaign_id}/test-cases/{case_id}")
def delete_test_case(campaign_id: int, case_id: int,
                     user: User = Depends(require_admin),
                     db: Session = Depends(get_db)):
    x = db.query(TestCase).filter(TestCase.id == case_id,
                                  active_cases()).first()
    if not x:
        raise HTTPException(status_code=404, detail="用例不存在")
    if x.campaign_id:
        # 归档任务数据只读，禁止删除用例影响历史执行统计
        camp = db.query(Campaign).filter(Campaign.id == x.campaign_id).first()
        if camp and camp.status == "archived":
            raise HTTPException(status_code=403, detail="任务已归档，数据只读")
    soft_delete_case(db, x, user.id)
    db.commit()
    return {"ok": True}


class IdsIn(BaseModel):
    ids: list[int] = []


@router.post("/{campaign_id}/test-cases/batch-delete")
def batch_delete_test_cases(campaign_id: int, data: IdsIn,
                            user: User = Depends(require_admin),
                            db: Session = Depends(get_db)):
    """批量删除用例（仅管理员）：进入回收站，执行记录与评审数据保留以便恢复"""
    require_admin(user)
    deleted = 0
    for case_id in data.ids:
        try:
            delete_test_case(campaign_id, case_id, user, db)
            deleted += 1
        except HTTPException:
            continue
    return {"ok": True, "deleted": deleted}


@router.post("/{campaign_id}/test-cases/batch-copy")
def batch_copy_test_cases(campaign_id: int, data: IdsIn,
                          user: User = Depends(require_admin),
                          db: Session = Depends(get_db)):
    """批量复制用例：标题追加「（副本）」，编号由系统自动生成，评审状态重置为草稿（仅管理员）"""
    created = 0
    for case_id in data.ids:
        x = db.query(TestCase).filter(TestCase.id == case_id,
                                      active_cases()).first()
        if not x:
            continue
        db.add(TestCase(campaign_id=0,
                        code=next_code(db, TestCase, campaign_id, "TC"),
                        requirement_id=x.requirement_id,
                        test_point_id=x.test_point_id,
                        title=(x.title or "") + "（副本）",
                        priority=x.priority, case_type=x.case_type,
                        test_env=x.test_env, module=x.module,
                        precondition=x.precondition, steps=x.steps,
                        expected=x.expected))
        db.flush()
        created += 1
    db.commit()
    return {"ok": True, "created": created}


class TestCaseBatchUpdateIn(BaseModel):
    ids: list[int] = []
    fields: dict = {}


@router.post("/{campaign_id}/test-cases/batch-update")
def batch_update_test_cases(campaign_id: int, data: TestCaseBatchUpdateIn,
                            user: User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    """批量修改用例：仅应用 fields 中给出的字段，未给出的保持不变（标题不允许批量修改）"""
    allowed = {"requirement_id", "test_point_id", "ref_code",
               "priority", "case_type", "test_env",
               "precondition", "steps", "expected"}
    unknown = sorted(set(data.fields) - allowed)
    if unknown:
        raise HTTPException(status_code=400,
                            detail="不支持的字段：" + "、".join(unknown))
    if not data.ids:
        raise HTTPException(status_code=400, detail="未选择用例")
    if not data.fields:
        raise HTTPException(status_code=400, detail="未选择要修改的字段")
    updated, errors = 0, []
    for cid in data.ids:
        try:
            update_test_case(campaign_id, cid,
                             TestCaseUpdate(**data.fields), user, db)
            updated += 1
        except HTTPException as e:
            errors.append(f"用例#{cid}：{e.detail}")
    return {"ok": True, "updated": updated, "errors": errors}


# ---------------- 用例评审（会签制） ----------------

class SubmitReviewIn(BaseModel):
    case_ids: list[int]
    reviewer_ids: list[int]
    remark: str = ""


class ReviewIn(BaseModel):
    action: str            # approve / reject
    remark: str = ""


@router.post("/{campaign_id}/test-cases/submit-review")
def submit_case_review(campaign_id: int, data: SubmitReviewIn,
                       user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    require_library(db, user, campaign_id)
    if not data.case_ids:
        raise HTTPException(status_code=400, detail="未选择用例")
    if not data.reviewer_ids:
        raise HTTPException(status_code=400, detail="请至少指定一名评审人")
    # 校验评审人存在
    valid_ids = {u.id for u in db.query(User.id).filter(
        User.id.in_(data.reviewer_ids), User.active == True).all()}
    invalid = set(data.reviewer_ids) - valid_ids
    if invalid:
        raise HTTPException(status_code=400, detail=f"评审人不存在或已停用: {invalid}")
    cases = db.query(TestCase).filter(
        TestCase.id.in_(data.case_ids),
        active_cases()).all()
    now = datetime.now()
    count = 0
    for x in cases:
        if x.review_status not in ("draft", "rejected"):
            continue
        x.review_status = "reviewing"
        x.final_reviewed_at = None
        x.updated_at = now
        # 重置评审人列表
        db.query(CaseReviewer).filter(CaseReviewer.case_id == x.id).delete(
            synchronize_session=False)
        for rid in data.reviewer_ids:
            db.add(CaseReviewer(case_id=x.id, reviewer_id=rid,
                                decision="pending", created_at=now))
        db.add(CaseReviewLog(case_id=x.id, action="submit",
                             operator_id=user.id,
                             remark=data.remark or "提交评审",
                             created_at=now))
        count += 1
    db.commit()
    return {"submitted": count}


@router.post("/{campaign_id}/test-cases/{case_id}/review")
def review_case(campaign_id: int, case_id: int, data: ReviewIn,
                user: User = Depends(get_current_user),
                db: Session = Depends(get_db)):
    require_library(db, user, campaign_id)
    if data.action not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="评审动作不合法")
    x = db.query(TestCase).filter(TestCase.id == case_id,
                                  active_cases()).first()
    if not x:
        raise HTTPException(status_code=404, detail="用例不存在")
    if x.review_status != "reviewing":
        raise HTTPException(status_code=400, detail="该用例当前不处于待评审状态")
    cr = db.query(CaseReviewer).filter(
        CaseReviewer.case_id == case_id,
        CaseReviewer.reviewer_id == user.id).first()
    if not cr:
        raise HTTPException(status_code=403, detail="你不是该用例的指定评审人")
    if cr.decision != "pending":
        raise HTTPException(status_code=400, detail="你已完成评审，不可重复操作")
    now = datetime.now()
    cr.decision = "approved" if data.action == "approve" else "rejected"
    cr.remark = data.remark
    cr.reviewed_at = now
    db.add(CaseReviewLog(case_id=case_id, action=data.action,
                         operator_id=user.id, remark=data.remark,
                         created_at=now))
    # 会签判定
    reviewers = db.query(CaseReviewer).filter(
        CaseReviewer.case_id == case_id).all()
    decisions = [r.decision for r in reviewers]
    if "rejected" in decisions:
        x.review_status = "rejected"
        x.final_reviewed_at = now
    elif all(d == "approved" for d in decisions):
        x.review_status = "approved"
        x.final_reviewed_at = now
    else:
        x.review_status = "reviewing"
    x.updated_at = now
    db.commit()
    return {"review_status": x.review_status}


@router.get("/{campaign_id}/test-cases/{case_id}/review-logs")
def list_case_review_logs(campaign_id: int, case_id: int,
                          user: User = Depends(get_current_user),
                          db: Session = Depends(get_db)):
    require_campaign(db, user, campaign_id)
    x = db.query(TestCase).filter(TestCase.id == case_id,
                                  TestCase.campaign_id == campaign_id,
                                  active_cases()).first()
    if not x:
        raise HTTPException(status_code=404, detail="用例不存在")
    logs = db.query(CaseReviewLog).filter(
        CaseReviewLog.case_id == case_id).order_by(CaseReviewLog.id).all()
    user_map = {u.id: u for u in db.query(User).all()}
    return [{
        "id": l.id, "action": l.action,
        "operator_id": l.operator_id,
        "operator_name": user_map[l.operator_id].display_name
            if l.operator_id in user_map else "",
        "remark": l.remark or "",
        "created_at": str(l.created_at) if l.created_at else "",
    } for l in logs]


# ---------------- 标准模板导入（按编号 upsert） ----------------

def _read_upload(file: UploadFile) -> bytes:
    raw = file.file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="文件为空")
    return raw


@router.post("/{campaign_id}/import/requirements")
def import_requirements(campaign_id: int, file: UploadFile = File(...),
                        user: User = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    require_library(db, user, campaign_id)
    # campaign_id=0 表示测试资产总库导入：跳过任务校验，全库范围匹配，新建记录归属总库
    c = require_campaign(db, user, campaign_id) if campaign_id else None
    cid = c.id if c else 0
    try:
        rows = xp.parse_requirements(_read_upload(file))
    except Exception:
        raise HTTPException(status_code=400, detail="解析失败，请使用标准需求模板（.xlsx）")
    if not rows:
        raise HTTPException(status_code=400, detail="未解析到需求数据")
    created = updated = skipped = 0
    errors = []
    # 已有需求按「编号」或「标题」匹配：编号为空或对不上时按标题自适应关联，命中则覆盖更新
    existing_q = db.query(RequirementItem).filter(active_requirements())
    if c:
        existing_q = existing_q.filter(RequirementItem.campaign_id == c.id)
    existing = existing_q.all()
    by_code = {r.code: r for r in existing if r.code}
    by_title = {r.title: r for r in existing if r.title}
    for row in rows:
        title = row["title"].strip()
        if not title:
            skipped += 1
            errors.append("存在需求标题为空的行，已跳过")
            continue
        item = by_code.get(row["code"]) or by_title.get(title)
        if item:
            if not item.code:  # 历史导入产生的空编号，导入时补自动编号
                item.code = next_code(db, RequirementItem, cid, "REQ")
                db.flush()
            item.title = title
            item.description = row["description"]
            item.priority = row["priority"]
            item.req_type = row["req_type"]
            if row.get("source"):
                # 旧模板中的「设计」统一规范为更名后的「新增设计」
                item.source = "新增设计" if row["source"] == "设计" else row["source"]
            if row.get("system_type"):
                item.system_type = row["system_type"]
            item.module = row["module"]
            item.acceptance = row["acceptance"]
            if row.get("developer"):
                item.developer = row["developer"]
            item.updated_at = datetime.now()
            updated += 1
        else:
            item = RequirementItem(campaign_id=cid,
                                   code=next_code(db, RequirementItem, cid, "REQ"),
                                   title=title,
                                   description=row["description"],
                                   priority=row["priority"], req_type=row["req_type"],
                                   source=row.get("source") or "新增设计",
                                   system_type=row.get("system_type") or "",
                                   module=row["module"], developer=row.get("developer", ""),
                                   acceptance=row["acceptance"])
            db.add(item)
            db.flush()
            created += 1
        # 编号由系统自动生成，文件编号仅用于匹配；同文件内同编号的行复用同一需求
        if row["code"]:
            by_code[row["code"]] = item
        if item.code:
            by_code[item.code] = item
        by_title[title] = item
    db.commit()
    return {"ok": True, "created": created, "updated": updated,
            "skipped": skipped, "errors": errors[:5]}


@router.post("/{campaign_id}/import/test-points")
def import_test_points(campaign_id: int, file: UploadFile = File(...),
                       user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    require_library(db, user, campaign_id)
    # campaign_id=0 表示测试资产总库导入：跳过任务校验，全库范围匹配，新建记录归属总库
    c = require_campaign(db, user, campaign_id) if campaign_id else None
    cid = c.id if c else 0
    try:
        rows = xp.parse_test_points(_read_upload(file))
    except Exception:
        raise HTTPException(status_code=400, detail="解析失败，请使用标准测试点模板（.xlsx）")
    if not rows:
        raise HTTPException(status_code=400, detail="未解析到测试点数据")
    created = updated = skipped = 0
    errors = []
    # 关联需求仅按需求标题匹配，不再使用需求编号
    reqs_q = db.query(RequirementItem).filter(active_requirements())
    points_q = db.query(TestPoint).filter(active_points())
    if c:
        reqs_q = reqs_q.filter(RequirementItem.campaign_id == c.id)
        points_q = points_q.filter(TestPoint.campaign_id == c.id)
    reqs = reqs_q.all()
    req_by_title = {r.title: r for r in reqs if r.title}
    points = points_q.all()
    pt_by_code = {p.code: p for p in points if p.code}
    pt_by_key = {(p.requirement_id, p.title): p for p in points if p.title}
    used_codes = set()  # 文件内已用过的测试点编号（重复编号视为不同测试点）
    for row in rows:
        if not row["title"].strip():
            skipped += 1
            errors.append("存在测试点标题为空的行，已跳过")
            continue
        rkey = row["requirement_code"].strip()
        req = req_by_title.get(rkey)
        if not req:
            skipped += 1
            errors.append(f"测试点 {row['code'] or row['title']} 的关联需求 "
                          f"{rkey or '（空）'} 不存在，已跳过")
            continue
        title = row["title"].strip()
        raw_code = row["code"]
        match_code = raw_code if raw_code not in used_codes else ""
        if raw_code:
            used_codes.add(raw_code)
        point = pt_by_code.get(match_code)
        # 编号命中但属于其它需求且标题不同：视为不同测试点，避免把别的需求的测试点搬走
        if point is not None and point.requirement_id != req.id \
                and point.title != row["title"].strip():
            point = None
        if point is None:
            point = pt_by_key.get((req.id, row["title"].strip()))
        if point:
            if not point.code:  # 历史导入产生的空编号，导入时补自动编号
                point.code = next_code(db, TestPoint, cid, "TP")
                db.flush()
            point.requirement_id = req.id
            point.title = title
            point.design_method = row["design_method"]
            point.expected = row["expected"]
            point.updated_at = datetime.now()
            updated += 1
        else:
            point = TestPoint(campaign_id=cid,
                              code=next_code(db, TestPoint, cid, "TP"),
                              requirement_id=req.id, title=title,
                              design_method=row["design_method"],
                              expected=row["expected"])
            db.add(point)
            db.flush()
            created += 1
        pt_by_key[(req.id, title)] = point
    db.commit()
    return {"ok": True, "created": created, "updated": updated,
            "skipped": skipped, "errors": errors[:5]}


@router.post("/{campaign_id}/import/req-points")
def import_req_points(campaign_id: int, file: UploadFile = File(...),
                      user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    """合并导入：一行 = 一个测试点，需求按编号去重建/更新，测试点逐行建/更新"""
    require_library(db, user, campaign_id)
    # campaign_id=0 表示测试资产总库导入：跳过任务校验，全库范围匹配，新建记录归属总库
    c = require_campaign(db, user, campaign_id) if campaign_id else None
    cid = c.id if c else 0
    try:
        rows = xp.parse_req_points(_read_upload(file))
    except Exception:
        raise HTTPException(status_code=400, detail="解析失败，请使用需求+测试点合并模板（.xlsx）")
    if not rows:
        raise HTTPException(status_code=400, detail="未解析到数据")
    req_created = req_updated = pt_created = pt_updated = skipped = 0
    errors = []
    # 需求按编号优先、标题兜底匹配；测试点按编号优先、同需求下标题兜底匹配
    reqs_q = db.query(RequirementItem).filter(active_requirements())
    pts_q = db.query(TestPoint).filter(active_points())
    if c:
        reqs_q = reqs_q.filter(RequirementItem.campaign_id == c.id)
        pts_q = pts_q.filter(TestPoint.campaign_id == c.id)
    existing_reqs = reqs_q.all()
    req_by_code = {r.code: r for r in existing_reqs if r.code}
    req_by_title = {r.title: r for r in existing_reqs if r.title}
    existing_pts = pts_q.all()
    pt_by_code = {p.code: p for p in existing_pts if p.code}
    pt_by_key = {(p.requirement_id, p.title): p for p in existing_pts}
    seen_req = set()  # 已按文件内容覆盖过的需求（同文件后续行不重复覆盖）
    used_pt_codes = set()  # 文件内已用过的测试点编号（重复编号视为不同测试点）
    now = datetime.now()
    for row in rows:
        req = None
        rcode = row["req_code"].strip()
        rtitle = row["req_title"].strip()
        if rcode or rtitle:
            req = req_by_code.get(rcode) or req_by_title.get(rtitle)
            if req:
                if req.id not in seen_req:
                    if not req.code:  # 历史导入产生的空编号，导入时补自动编号
                        req.code = next_code(db, RequirementItem, cid, "REQ")
                        db.flush()
                    if rtitle:
                        req.title = rtitle
                    req.description = row["req_description"]
                    req.module = row["req_module"]
                    req.priority = row["req_priority"]
                    if row["req_type"] is not None:
                        req.req_type = row["req_type"]
                    if row.get("req_source"):
                        req.source = ("新增设计" if row["req_source"] == "设计"
                                      else row["req_source"])
                    if row.get("system_type"):
                        req.system_type = row["system_type"]
                    req.developer = row["developer"]
                    req.tester = row["tester"]
                    if row["req_acceptance"] is not None:
                        req.acceptance = row["req_acceptance"]
                    req.updated_at = now
                    req_updated += 1
                    seen_req.add(req.id)
                if rcode:
                    req_by_code[rcode] = req
                if rtitle:
                    req_by_title[rtitle] = req
            else:
                if not rtitle:
                    skipped += 1
                    errors.append(f"需求 {rcode or '（空编号）'} 标题为空，已跳过整行")
                    continue
                req = RequirementItem(campaign_id=cid,
                                      code=next_code(db, RequirementItem, cid, "REQ"),
                                      title=rtitle,
                                      description=row["req_description"],
                                      priority=row["req_priority"],
                                      req_type=row["req_type"] or "",
                                      source=row.get("req_source") or "新增设计",
                                      system_type=row.get("system_type") or "",
                                      module=row["req_module"],
                                      developer=row["developer"],
                                      tester=row["tester"],
                                      acceptance=row["req_acceptance"] or "")
                db.add(req)
                db.flush()
                req_created += 1
                seen_req.add(req.id)
                if rcode:
                    req_by_code[rcode] = req
                if rtitle:
                    req_by_title[rtitle] = req
        # 测试点
        pt_code = row["point_code"].strip()
        pt_title = row["point_title"].strip()
        if pt_code or pt_title:
            if not pt_title:
                skipped += 1
                errors.append(f"测试点 {pt_code or '（空编号）'} 描述为空，已跳过")
                continue
            if not req:
                skipped += 1
                errors.append(f"测试点 {pt_code or pt_title} 缺少需求信息，已跳过")
                continue
            raw_code = pt_code
            match_code = raw_code if raw_code not in used_pt_codes else ""
            if raw_code:
                used_pt_codes.add(raw_code)
            pt = pt_by_code.get(match_code)
            # 编号命中但属于其它需求且描述不同：视为不同测试点，避免把别的需求的测试点搬走
            if pt is not None and pt.requirement_id != req.id \
                    and pt.title != pt_title:
                pt = None
            if pt is None:
                pt = pt_by_key.get((req.id, pt_title))
            if pt:
                if not pt.code:  # 历史导入产生的空编号，导入时补自动编号
                    pt.code = next_code(db, TestPoint, cid, "TP")
                    db.flush()
                pt.requirement_id = req.id
                pt.title = pt_title
                pt.design_method = row["design_method"]
                pt.updated_at = now
                pt_updated += 1
            else:
                pt = TestPoint(campaign_id=cid,
                               code=next_code(db, TestPoint, cid, "TP"),
                               requirement_id=req.id,
                               title=pt_title,
                               design_method=row["design_method"])
                db.add(pt)
                db.flush()
                pt_created += 1
            pt_by_key[(req.id, pt_title)] = pt
    db.commit()
    return {"ok": True, "req_created": req_created, "req_updated": req_updated,
            "point_created": pt_created, "point_updated": pt_updated,
            "skipped": skipped, "errors": errors[:5]}


@router.post("/{campaign_id}/import/test-cases")
def import_test_cases(campaign_id: int, file: UploadFile = File(...),
                      user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    require_library(db, user, campaign_id)
    # campaign_id=0 表示测试资产总库导入：跳过任务校验，全库范围匹配，新建记录归属总库
    c = require_campaign(db, user, campaign_id) if campaign_id else None
    cid = c.id if c else 0
    try:
        rows = xp.parse_test_cases(_read_upload(file))
    except Exception:
        raise HTTPException(status_code=400, detail="解析失败，请使用标准用例模板（.xlsx）")
    if not rows:
        raise HTTPException(status_code=400, detail="未解析到用例数据")
    created = updated = skipped = 0
    errors = []
    # 关联需求 / 关联测试点仅按名称匹配，不参与编号匹配
    reqs_q = db.query(RequirementItem).filter(active_requirements())
    points_q = db.query(TestPoint).filter(active_points())
    if c:
        reqs_q = reqs_q.filter(RequirementItem.campaign_id == c.id)
        points_q = points_q.filter(TestPoint.campaign_id == c.id)
    reqs = reqs_q.all()
    req_by_title = {r.title: r for r in reqs if r.title}
    points = points_q.all()
    pt_by_title = {}
    for p in points:
        if p.title:
            pt_by_title.setdefault(p.title, []).append(p)
    # 用例按编号优先、同关联下标题兜底匹配，命中即覆盖更新
    cases_q = db.query(TestCase).filter(active_cases())
    if c:
        cases_q = cases_q.filter(TestCase.campaign_id == c.id)
    cases = cases_q.all()
    case_by_code = {x.code: x for x in cases if x.code}
    case_by_key = {(x.test_point_id, x.title): x for x in cases}
    used_codes = set()  # 文件内已用过的用例编号（重复编号视为不同用例）
    for row in rows:
        title = row["title"].strip()
        if not title:
            skipped += 1
            errors.append("存在用例标题为空的行，已跳过")
            continue
        # 关联名称匹配不到时不跳过：用例照常导入，关联留空（孤用例）
        rtitle = row["requirement_title"].strip()
        req = req_by_title.get(rtitle) if rtitle else None
        if rtitle and not req:
            errors.append(f"用例 {row['code'] or title} 的关联需求 {rtitle} 不存在，"
                          f"已作为孤用例导入")
        ptitle = row["test_point_title"].strip()
        point = None
        if ptitle:
            candidates = pt_by_title.get(ptitle, [])
            if req:
                candidates = [p for p in candidates if p.requirement_id == req.id]
            if not candidates:
                errors.append(f"用例 {row['code'] or title} 的关联测试点 "
                              f"{ptitle} 不存在，未关联测试点")
            elif not req and len(candidates) > 1:
                errors.append(f"用例 {row['code'] or title} 的关联测试点 {ptitle} "
                              f"名称不唯一，未关联测试点")
            else:
                point = candidates[0]
        requirement_id = req.id if req else (point.requirement_id if point else None)
        point_id = point.id if point else None
        raw_code = row["code"]
        match_code = raw_code if raw_code not in used_codes else ""
        if raw_code:
            used_codes.add(raw_code)
        case = case_by_code.get(match_code) or case_by_key.get((point_id, title))
        if case:
            if not case.code:  # 历史导入产生的空编号，导入时补自动编号
                case.code = next_code(db, TestCase, cid, "TC")
                db.flush()
            case.test_point_id = point_id
            case.requirement_id = requirement_id
            case.title = title
            case.priority = row["priority"]
            case.case_type = row["case_type"]
            if row["test_env"] is not None:
                case.test_env = row["test_env"]
            if row["module"] is not None:  # 旧模板的所属模块字段（已废弃，仅兼容存量）
                case.module = row["module"]
            case.precondition = row["precondition"]
            case.steps = row["steps"]
            case.expected = row["expected"]
            case.updated_at = datetime.now()
            updated += 1
        else:
            case = TestCase(campaign_id=cid,
                            code=next_code(db, TestCase, cid, "TC"),
                            title=title,
                            requirement_id=requirement_id,
                            test_point_id=point_id, priority=row["priority"],
                            case_type=row["case_type"],
                            test_env=row["test_env"] or "",
                            module=row["module"] or "",
                            precondition=row["precondition"], steps=row["steps"],
                            expected=row["expected"])
            db.add(case)
            db.flush()
            created += 1
        case_by_key[(point_id, title)] = case
    db.commit()
    return {"ok": True, "created": created, "updated": updated,
            "skipped": skipped, "errors": errors[:5]}


# ---------------- 追溯矩阵 ----------------

@router.get("/{campaign_id}/trace")
def trace_matrix(campaign_id: int, user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id)
    scope_ids, scope_point_ids = _campaign_scope_assets(db, c.id)
    # 追溯矩阵 = 任务自有资产 ∪ 迭代测试范围并集内的总库资产（含手动增补）
    req_conds = [RequirementItem.campaign_id == c.id]
    p_conds = [TestPoint.campaign_id == c.id]
    case_conds = [TestCase.campaign_id == c.id]
    if scope_ids:
        req_conds.append(RequirementItem.id.in_(scope_ids))
        p_conds.append(TestPoint.requirement_id.in_(scope_ids))
        case_conds.append(TestCase.requirement_id.in_(scope_ids))
    if scope_point_ids:
        case_conds.append(TestCase.test_point_id.in_(scope_point_ids))
    reqs = (db.query(RequirementItem)
            .filter(active_requirements(), or_(*req_conds))
            .order_by(RequirementItem.id).all())
    points = (db.query(TestPoint)
              .filter(active_points(), or_(*p_conds))
              .order_by(TestPoint.id).all())
    cases = (db.query(TestCase)
             .filter(active_cases(), or_(*case_conds))
             .order_by(TestCase.id).all())
    cases_by_point = {}
    for x in cases:
        cases_by_point.setdefault(x.test_point_id, []).append(x)
    points_by_req = {}
    for p in points:
        points_by_req.setdefault(p.requirement_id, []).append(p)
    return [{
        "id": r.id, "code": r.code, "title": r.title, "priority": r.priority,
        "module": r.module, "developer": r.developer, "tester": r.tester,
        "points": [{
            "id": p.id, "code": p.code, "title": p.title,
            "cases": [{"id": x.id, "code": x.code, "title": x.title,
                       "priority": x.priority, "case_type": x.case_type}
                      for x in cases_by_point.get(p.id, [])],
        } for p in points_by_req.get(r.id, [])],
    } for r in reqs]


# ---------------- 回收站（软删除恢复 / 彻底删除） ----------------

class RecycleIn(BaseModel):
    type: str = "requirement"
    ids: list[int] = []


class RecycleEmptyIn(BaseModel):
    type: str = "requirement"


RECYCLE_TYPES = ("requirement", "point", "case")


def _check_type(value: str):
    if value not in RECYCLE_TYPES:
        raise HTTPException(status_code=400, detail="回收站类型不合法")


def _recycle_scope(db: Session, campaign_id: int, kind: str):
    """只列最上层被删对象：需求被删时，其子树在需求条目内整体恢复"""
    if kind == "requirement":
        return (db.query(RequirementItem)
                .filter(RequirementItem.campaign_id == campaign_id,
                        RequirementItem.deleted_at.isnot(None))
                .order_by(RequirementItem.deleted_at.desc()).all())
    if kind == "point":
        req_ids = {x[0] for x in db.query(RequirementItem.id)
                   .filter(RequirementItem.campaign_id == campaign_id,
                           RequirementItem.deleted_at.is_(None)).all()}
        return (db.query(TestPoint)
                .filter(TestPoint.campaign_id == campaign_id,
                        TestPoint.deleted_at.isnot(None),
                        TestPoint.requirement_id.in_(req_ids))
                .order_by(TestPoint.deleted_at.desc()).all()) if req_ids else []
    point_ids = {x[0] for x in db.query(TestPoint.id)
                 .filter(TestPoint.campaign_id == campaign_id,
                         TestPoint.deleted_at.is_(None)).all()}
    conds = [TestCase.test_point_id.is_(None)]
    if point_ids:
        conds.append(TestCase.test_point_id.in_(point_ids))
    return (db.query(TestCase)
            .filter(TestCase.campaign_id == campaign_id,
                    TestCase.deleted_at.isnot(None),
                    or_(*conds))
            .order_by(TestCase.deleted_at.desc()).all())


@router.get("/{campaign_id}/recycle")
def list_recycle(campaign_id: int, type: str = "requirement",
                 user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    _check_type(type)
    c = require_campaign(db, user, campaign_id)
    user_map = {u.id: u.display_name for u in db.query(User).all()}
    counts = {k: len(_recycle_scope(db, c.id, k)) for k in RECYCLE_TYPES}
    items = _recycle_scope(db, c.id, type)
    out = []
    if type == "requirement":
        points = db.query(TestPoint).filter(
            TestPoint.campaign_id == c.id).all()
        pts_by_req = {}
        for p in points:
            pts_by_req.setdefault(p.requirement_id, []).append(p)
        for r in items:
            subtree_points = pts_by_req.get(r.id, [])
            out.append({
                "id": r.id, "code": r.code, "title": r.title,
                "deleted_at": str(r.deleted_at or ""),
                "deleted_by": user_map.get(r.deleted_by, ""),
                "detail": f"{len(subtree_points)} 个测试点；关联用例保留，不随需求删除",
            })
    elif type == "point":
        req_map = {r.id: r for r in db.query(RequirementItem).filter(
            RequirementItem.campaign_id == c.id).all()}
        for p in items:
            req = req_map.get(p.requirement_id)
            n = sum(1 for x in db.query(TestCase.id).filter(
                TestCase.test_point_id == p.id).all())
            out.append({
                "id": p.id, "code": p.code, "title": p.title,
                "deleted_at": str(p.deleted_at or ""),
                "deleted_by": user_map.get(p.deleted_by, ""),
                "parent": f"{req.code} {req.title}".strip() if req else "",
                "detail": f"{n} 个用例",
            })
    else:
        point_map = {p.id: p for p in db.query(TestPoint).filter(
            TestPoint.campaign_id == c.id).all()}
        req_map = {r.id: r for r in db.query(RequirementItem).filter(
            RequirementItem.campaign_id == c.id).all()}
        for x in items:
            p = point_map.get(x.test_point_id)
            req = req_map.get(p.requirement_id if p else x.requirement_id)
            if p:
                parent = f"{req.code} {req.title} / {p.code} {p.title}".strip() if req else ""
            else:
                parent = f"{req.code} {req.title}".strip() if req else ""
            out.append({
                "id": x.id, "code": x.code, "title": x.title,
                "deleted_at": str(x.deleted_at or ""),
                "deleted_by": user_map.get(x.deleted_by, ""),
                "parent": parent,
            })
    return {"counts": counts, "items": out}


@router.post("/{campaign_id}/recycle/restore")
def restore_recycle(campaign_id: int, data: RecycleIn,
                    user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    _check_type(data.type)
    require_library(db, user, campaign_id)
    restored = 0
    for rid in data.ids:
        if data.type == "requirement":
            obj = db.query(RequirementItem).filter(
                RequirementItem.id == rid,
                RequirementItem.campaign_id == campaign_id,
                RequirementItem.deleted_at.isnot(None)).first()
            if obj:
                restore_requirement(db, obj)
                restored += 1
        elif data.type == "point":
            obj = db.query(TestPoint).filter(
                TestPoint.id == rid,
                TestPoint.campaign_id == campaign_id,
                TestPoint.deleted_at.isnot(None)).first()
            if not obj:
                continue
            parent = db.query(RequirementItem).filter(
                RequirementItem.id == obj.requirement_id,
                RequirementItem.deleted_at.is_(None)).first()
            if not parent:
                raise HTTPException(status_code=400,
                                    detail="所属需求在回收站中，请先恢复需求")
            restore_point(db, obj)
            restored += 1
        else:
            obj = db.query(TestCase).filter(
                TestCase.id == rid,
                TestCase.campaign_id == campaign_id,
                TestCase.deleted_at.isnot(None)).first()
            if not obj:
                continue
            point = db.query(TestPoint).filter(
                TestPoint.id == obj.test_point_id).first()
            if not point or point.deleted_at is not None:
                raise HTTPException(status_code=400,
                                    detail="所属测试点在回收站中，请先恢复测试点或需求")
            restore_case(db, obj)
            restored += 1
    db.commit()
    return {"ok": True, "restored": restored}


@router.post("/{campaign_id}/recycle/purge")
def purge_recycle(campaign_id: int, data: RecycleIn,
                  user: User = Depends(require_admin),
                  db: Session = Depends(get_db)):
    _check_type(data.type)
    require_admin(user)
    require_library(db, user, campaign_id)
    purged = 0
    blocked = []
    for rid in data.ids:
        if data.type == "requirement":
            obj = db.query(RequirementItem).filter(
                RequirementItem.id == rid,
                RequirementItem.campaign_id == campaign_id,
                RequirementItem.deleted_at.isnot(None)).first()
            if obj:
                purge_requirement(db, obj)
                purged += 1
        elif data.type == "point":
            obj = db.query(TestPoint).filter(
                TestPoint.id == rid,
                TestPoint.campaign_id == campaign_id,
                TestPoint.deleted_at.isnot(None)).first()
            if obj:
                n = point_executions_count(db, obj.id)
                if n:
                    blocked.append({"id": obj.id, "code": obj.code,
                                    "title": obj.title, "executions": n})
                    continue
                purge_point(db, obj)
                purged += 1
        else:
            obj = db.query(TestCase).filter(
                TestCase.id == rid,
                TestCase.campaign_id == campaign_id,
                TestCase.deleted_at.isnot(None)).first()
            if obj:
                n = case_executions_count(db, obj.id)
                if n:
                    blocked.append({"id": obj.id, "code": obj.code,
                                    "title": obj.title, "executions": n})
                    continue
                purge_case(db, obj)
                purged += 1
    db.commit()
    return {"ok": True, "purged": purged, "blocked": blocked}


@router.post("/{campaign_id}/recycle/empty")
def empty_recycle(campaign_id: int, data: RecycleEmptyIn,
                  user: User = Depends(require_admin),
                  db: Session = Depends(get_db)):
    """清空某类回收站（彻底删除，不可恢复）；存在执行记录的用例/测试点跳过"""
    _check_type(data.type)
    require_admin(user)
    require_library(db, user, campaign_id)
    items = _recycle_scope(db, campaign_id, data.type)
    purged = 0
    blocked = []
    for obj in items:
        if data.type == "requirement":
            purge_requirement(db, obj)
            purged += 1
        elif data.type == "point":
            n = point_executions_count(db, obj.id)
            if n:
                blocked.append({"id": obj.id, "code": obj.code,
                                "title": obj.title, "executions": n})
                continue
            purge_point(db, obj)
            purged += 1
        else:
            n = case_executions_count(db, obj.id)
            if n:
                blocked.append({"id": obj.id, "code": obj.code,
                                "title": obj.title, "executions": n})
                continue
            purge_case(db, obj)
            purged += 1
    db.commit()
    return {"ok": True, "purged": purged, "blocked": blocked}
