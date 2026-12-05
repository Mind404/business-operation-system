# 统计分析：库对象维度分布、基于用例执行结果的通过率、执行明细与缺陷清单
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from database import get_db
from models import (User, Campaign, Round, RequirementItem, TestPoint, TestCase,
                    IterationCase, TestExecution, Defect, DefectDeletion)
from defects import sync_defect_from_execution, sync_execution_defects
from security import get_current_user, require_admin
from services import (EXECUTED_RESULTS, campaign_query, require_campaign,
                      require_iteration)
from soft_delete import active_requirements, active_points, active_cases
from routers.quality import _campaign_scope_assets

router = APIRouter(prefix="/api/analytics", tags=["analytics"])


def _visible_campaign_ids(db: Session, user: User):
    return [c.id for c in campaign_query(db, user).all()]


def _visible_assets(db: Session, user: User, campaign_id=None):
    """可见资产 ID 集合：任务自有资产 ∪ 任务测试范围并集内的总库资产。
    总库模式下需求/测试点/用例归属 campaign_id=0，仅按任务 id 过滤会漏统计，
    与任务级页面（quality._campaign_scope_assets）保持同一口径。"""
    ids = [campaign_id] if campaign_id else _visible_campaign_ids(db, user)
    if not ids:
        return set(), set(), set()
    req_ids = {x[0] for x in db.query(RequirementItem.id)
               .filter(RequirementItem.campaign_id.in_(ids)).all()}
    point_ids = {x[0] for x in db.query(TestPoint.id)
                 .filter(TestPoint.campaign_id.in_(ids)).all()}
    case_ids = {x[0] for x in db.query(TestCase.id)
                .filter(TestCase.campaign_id.in_(ids)).all()}
    for cid in ids:
        scope_req_ids, scope_point_ids = _campaign_scope_assets(db, cid)
        req_ids |= scope_req_ids
        point_ids |= scope_point_ids
        if not scope_req_ids and not scope_point_ids:
            continue
        conds = []
        if scope_req_ids:
            conds.append(TestCase.requirement_id.in_(scope_req_ids))
        if scope_point_ids:
            conds.append(TestCase.test_point_id.in_(scope_point_ids))
        case_ids |= {x[0] for x in db.query(TestCase.id)
                     .filter(TestCase.campaign_id == 0, or_(*conds)).all()}
    return req_ids, point_ids, case_ids


def _exec_query(db: Session, user: User, campaign_id=None, round_id=None):
    _, _, case_ids = _visible_assets(db, user, campaign_id)
    q = (db.query(TestExecution)
         .join(TestCase, TestExecution.case_id == TestCase.id)
         .join(Round, TestExecution.round_id == Round.id)
         .filter(TestExecution.case_id.in_(case_ids), active_cases()))
    if round_id:
        q = q.filter(TestExecution.round_id == round_id)
    return q


@router.get("/summary")
def summary(campaign_id: int = None, round_id: int = None,
            user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if campaign_id:
        require_campaign(db, user, campaign_id)
    if round_id:
        require_iteration(db, user, round_id)

    ids = [campaign_id] if campaign_id else _visible_campaign_ids(db, user)
    req_ids, point_ids, case_ids = _visible_assets(db, user, campaign_id)
    req_total = (db.query(RequirementItem)
                 .filter(RequirementItem.id.in_(req_ids),
                         active_requirements())
                 .count() if req_ids else 0)
    point_total = (db.query(TestPoint)
                   .filter(TestPoint.id.in_(point_ids), active_points())
                   .count() if point_ids else 0)
    case_total = (db.query(TestCase)
                  .filter(TestCase.id.in_(case_ids), active_cases())
                  .count() if case_ids else 0)

    q = _exec_query(db, user, campaign_id, round_id)
    # 与迭代统计同口径：已执行仅统计 pass/fail/blocked，UNEXECUTED(notrun) 不计入
    q_exec = q.filter(TestExecution.result.in_(EXECUTED_RESULTS))
    total = q_exec.count()
    passed = q_exec.filter(TestExecution.result == "pass").count()
    failed = q_exec.filter(TestExecution.result == "fail").count()
    blocked = q_exec.filter(TestExecution.result == "blocked").count()
    sync_execution_defects(db)
    bug_q = db.query(Defect)
    if campaign_id:
        bug_q = bug_q.filter(Defect.campaign_id == campaign_id)
    elif ids:
        bug_q = bug_q.filter(Defect.campaign_id.in_(ids))
    if round_id:
        bug_q = bug_q.filter(Defect.round_id == round_id)
    bug_total = bug_q.count()
    return {
        "requirement_count": req_total,
        "test_point_count": point_total,
        "case_design_total": case_total,
        "execution_total": total,
        "passed": passed, "failed": failed, "blocked": blocked,
        "notrun": total - passed - failed - blocked,
        "pass_rate": round(passed / total * 100, 1) if total else 0.0,
        "bug_total": bug_total,
    }


def _lib_group(db: Session, user: User, model, field, campaign_id=None):
    """库对象（需求/测试点/用例）按字段分组计数，与执行记录无关"""
    req_ids, point_ids, case_ids = _visible_assets(db, user, campaign_id)
    ref_ids = {RequirementItem: req_ids, TestPoint: point_ids,
               TestCase: case_ids}.get(model, set())
    if not ref_ids:
        return []
    active = (active_requirements() if model is RequirementItem
              else active_points() if model is TestPoint else active_cases())
    rows = (db.query(field, func.count())
            .select_from(model)
            .filter(model.id.in_(ref_ids), active)
            .group_by(field).all())
    out = [{"name": val or "未分类", "total": cnt} for val, cnt in rows]
    out.sort(key=lambda x: -x["total"])
    return out


@router.get("/by-req-type")
def by_req_type(campaign_id: int = None,
                user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """需求统计：按需求类型分类"""
    return _lib_group(db, user, RequirementItem, RequirementItem.req_type, campaign_id)


@router.get("/by-req-module")
def by_req_module(campaign_id: int = None,
                  user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """需求统计：按所属模块分类"""
    return _lib_group(db, user, RequirementItem, RequirementItem.module, campaign_id)


@router.get("/by-point-method")
def by_point_method(campaign_id: int = None,
                    user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """测试点统计：按测试方法分类"""
    return _lib_group(db, user, TestPoint, TestPoint.design_method, campaign_id)


@router.get("/by-case-type")
def by_case_type(campaign_id: int = None,
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """用例统计：按用例类型分类"""
    return _lib_group(db, user, TestCase, TestCase.case_type, campaign_id)


@router.get("/by-case-env")
def by_case_env(campaign_id: int = None,
                user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """用例统计：按测试环境分类"""
    return _lib_group(db, user, TestCase, TestCase.test_env, campaign_id)


@router.get("/cases")
def list_cases(
    campaign_id: int = None,
    round_id: int = None,
    module: str = None,
    case_type: str = None,
    priority: str = None,
    result: str = None,
    keyword: str = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """执行明细：用例 + 所属迭代 + 执行结果"""
    q = _exec_query(db, user, campaign_id, round_id)
    if module:
        q = q.filter(TestCase.module == module)
    if case_type:
        q = q.filter(TestCase.case_type == case_type)
    if priority:
        q = q.filter(TestCase.priority == priority)
    if result:
        q = q.filter(TestExecution.result == result)
    if keyword:
        kw = f"%{keyword}%"
        q = q.filter((TestCase.code.like(kw)) | (TestCase.title.like(kw)) |
                     (TestCase.module.like(kw)) | (TestExecution.actual.like(kw)))
    total = q.count()
    rows = (q.with_entities(TestExecution, TestCase, Round)
            .order_by(TestExecution.round_id.desc(), TestCase.id)
            .offset((page - 1) * page_size).limit(page_size).all())
    return {
        "total": total, "page": page, "page_size": page_size,
        "items": [{
            "id": e.id, "round_id": e.round_id,
            "iteration": r.version_no or r.name, "campaign_id": c.campaign_id,
            "case_id": c.id, "case_no": c.code, "case_name": c.title,
            "module": c.module, "case_type": c.case_type, "priority": c.priority,
            "expected": c.expected, "steps": c.steps,
            "result": e.result, "actual": e.actual, "executor": e.executor,
            "exec_date": e.exec_date, "bug_no": e.bug_no, "remark": e.remark,
        } for e, c, r in rows],
    }


DEFECT_STATUSES = ("待定位", "待修复", "已解决")


class DefectIn(BaseModel):
    description: str = ""
    status: str = ""
    zentao_url: str = None
    requirement_id: int = None
    test_point_id: int = None
    case_id: int = None
    round_id: int = None      # 所属版本（所属迭代），可编辑


class DefectCreateIn(BaseModel):
    campaign_id: int = 0
    round_id: int = 0
    requirement_id: int = 0
    case_id: int = 0
    description: str = ""
    zentao_url: str = ""
    status: str = "待修复"


def _check_status(status: str, current: str = "") -> str:
    value = (status or "").strip() or "待修复"
    if value != current and value not in DEFECT_STATUSES:
        raise HTTPException(status_code=400,
                            detail=f"缺陷状态只能是：{' / '.join(DEFECT_STATUSES)}")
    return value


def _defect_no(d) -> str:
    return f"BUG-{d.id:04d}"


def _detach_execution(db: Session, d, user: User):
    """切换所属版本前断开原执行记录关联：保留原执行记录内容不动，
    写入删除标记避免同步逻辑按原执行记录重复补建该缺陷。"""
    if not d.exec_id:
        return
    e = db.query(TestExecution).filter(TestExecution.id == d.exec_id).first()
    if e:
        db.add(DefectDeletion(exec_id=e.id,
                              description=(e.bug_no or "").strip(),
                              deleted_by=user.id))
    d.exec_id = None


@router.post("/bugs")
def create_defect(data: DefectCreateIn,
                  user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """新增缺陷：仅缺陷描述必填；填写迭代+用例时自动联动执行记录与执行统计"""
    description = (data.description or "").strip()
    if not description:
        raise HTTPException(status_code=400, detail="缺陷描述不能为空")
    status = _check_status(data.status)

    campaign_id = data.campaign_id or None
    r = None
    if data.round_id:
        r = require_iteration(db, user, data.round_id, editable=True)
        campaign_id = r.campaign_id
    elif campaign_id:
        require_campaign(db, user, campaign_id, editable=True)

    case = None
    if data.case_id:
        case = db.query(TestCase).filter(TestCase.id == data.case_id,
                                         active_cases()).first()
        if not case:
            raise HTTPException(status_code=404, detail="关联用例不存在")
        campaign_id = campaign_id or (case.campaign_id or None)

    requirement_id = data.requirement_id or None
    if requirement_id:
        req = db.query(RequirementItem).filter(
            RequirementItem.id == requirement_id,
            active_requirements()).first()
        if not req:
            raise HTTPException(status_code=404, detail="关联需求不存在")

    zentao_url = (data.zentao_url or "").strip()
    exec_id = None
    if r and case:
        e = db.query(TestExecution).filter(
            TestExecution.round_id == r.id,
            TestExecution.case_id == case.id).first()
        if e and db.query(Defect).filter(Defect.exec_id == e.id).first():
            raise HTTPException(status_code=400,
                                detail="该用例在此迭代已有缺陷记录，请直接编辑")
        if not e:
            link = db.query(IterationCase).filter(
                IterationCase.round_id == r.id,
                IterationCase.case_id == case.id).first()
            if not link:
                db.add(IterationCase(round_id=r.id, case_id=case.id))
            e = TestExecution(round_id=r.id, case_id=case.id, result="fail",
                              executor=user.display_name or user.username,
                              exec_date=date.today().isoformat())
            db.add(e)
            db.flush()
        # 重新登记该用例的缺陷时清除删除标记，避免自动同步忽略它
        db.query(DefectDeletion).filter(
            DefectDeletion.exec_id == e.id).delete(synchronize_session=False)
        # 禅道链接与执行记录备注保持同一内容（双向关联）
        if zentao_url:
            e.remark = zentao_url
        elif (e.remark or "").strip():
            zentao_url = e.remark.strip()
        e.bug_no = description
        e.defect_status = status
        e.updated_at = datetime.now()
        exec_id = e.id

    d = Defect(campaign_id=campaign_id, round_id=r.id if r else None,
               requirement_id=requirement_id, case_id=case.id if case else None,
               description=description, zentao_url=zentao_url,
               status=status, exec_id=exec_id, created_by=user.id)
    db.add(d)
    db.commit()
    return {"ok": True, "id": d.id, "exec_id": exec_id, "defect_no": _defect_no(d)}


def _defect_rows(db: Session, q):
    rows = (q.with_entities(Defect, TestCase, Round, RequirementItem, TestPoint)
            .order_by(Defect.id.desc()).all())
    execs = {}
    exec_ids = [d.exec_id for d, _, _, _, _ in rows if d.exec_id]
    if exec_ids:
        execs = {e.id: e for e in db.query(TestExecution)
                 .filter(TestExecution.id.in_(exec_ids)).all()}
    items = []
    for d, c, r, req, point in rows:
        e = execs.get(d.exec_id)
        items.append({
            "id": d.id,                              # 缺陷库主键
            "exec_id": d.exec_id,
            "defect_no": _defect_no(d),                # 系统自动生成
            "description": d.description,
            "zentao_url": d.zentao_url or "",
            "requirement_id": d.requirement_id,
            "requirement_code": req.code if req else "",
            "requirement_title": req.title if req else "",
            "test_point_id": d.test_point_id,
            "test_point_no": point.code if point else "",
            "test_point_title": point.title if point else "",
            "case_id": d.case_id,
            "case_no": c.code if c else "",
            "case_name": c.title if c else "",
            "version": r.version_no or r.name if r else "",
            "round_id": d.round_id,
            "campaign_id": d.campaign_id,
            "status": d.status or "待修复",
            # 根据填写情况自动带出的用例执行统计
            "exec_result": e.result if e else "",
            "executor": e.executor if e else "",
            "exec_date": e.exec_date if e else "",
            "exec_remark": (e.remark or "") if e else "",
        })
    return items


@router.get("/bugs")
def list_bugs(campaign_id: int = None, round_id: int = None,
              keyword: str = None,
              user: User = Depends(get_current_user),
              db: Session = Depends(get_db)):
    """缺陷跟踪：独立缺陷库；历史执行记录中的缺陷已自动迁移"""
    sync_execution_defects(db)
    if campaign_id:
        require_campaign(db, user, campaign_id)
    ids = _visible_campaign_ids(db, user)
    q = db.query(Defect).outerjoin(TestCase, Defect.case_id == TestCase.id) \
        .outerjoin(TestPoint, Defect.test_point_id == TestPoint.id) \
        .outerjoin(Round, Defect.round_id == Round.id) \
        .outerjoin(RequirementItem, Defect.requirement_id == RequirementItem.id)
    if campaign_id:
        q = q.filter(Defect.campaign_id == campaign_id)
    else:
        conds = []
        if ids:
            conds.append(Defect.campaign_id.in_(ids))
        if user.role == "admin":
            conds.append(Defect.campaign_id.is_(None))
        else:
            conds.append(and_(Defect.campaign_id.is_(None),
                              Defect.created_by == user.id))
        q = q.filter(or_(*conds))
    if round_id:
        q = q.filter(Defect.round_id == round_id)
    if keyword:
        kw = f"%{keyword}%"
        q = q.filter((Defect.description.like(kw)) | (Defect.zentao_url.like(kw)) |
                     (TestCase.title.like(kw)) | (TestCase.code.like(kw)) |
                     (RequirementItem.title.like(kw)))
    return _defect_rows(db, q)


class DefectBulkIn(BaseModel):
    """批量编辑/删除：仅传入的非空字段生效"""
    ids: list[int] = []
    description: str = None
    zentao_url: str = None
    status: str = None
    requirement_id: int = None
    test_point_id: int = None
    case_id: int = None


@router.put("/bugs/bulk")
def bulk_update_defects(data: DefectBulkIn,
                        user: User = Depends(require_admin),
                        db: Session = Depends(get_db)):
    """批量编辑缺陷状态与关联需求/测试点/用例（仅管理员）"""
    ids = [i for i in (data.ids or []) if i]
    if not ids:
        raise HTTPException(status_code=400, detail="请选择要编辑的缺陷")
    rows = db.query(Defect).filter(Defect.id.in_(ids)).all()
    if not rows:
        raise HTTPException(status_code=404, detail="缺陷记录不存在")

    status = _check_status(data.status) if (data.status or "").strip() else None
    requirement_id = data.requirement_id or None
    if requirement_id:
        req = db.query(RequirementItem).filter(
            RequirementItem.id == requirement_id,
            active_requirements()).first()
        if not req:
            raise HTTPException(status_code=404, detail="关联需求不存在")

    point = None
    if data.test_point_id:
        point = (db.query(TestPoint)
                 .filter(TestPoint.id == data.test_point_id,
                         active_points()).first())
        if not point:
            raise HTTPException(status_code=404, detail="关联测试点不存在")
        if requirement_id and point.requirement_id \
                and point.requirement_id != requirement_id:
            raise HTTPException(status_code=400,
                                detail="关联测试点不属于所选需求")

    case = None
    if data.case_id:
        case = (db.query(TestCase)
                .filter(TestCase.id == data.case_id, active_cases()).first())
        if not case:
            raise HTTPException(status_code=404, detail="关联用例不存在")
        case_req = case.requirement_id
        if not case_req and case.test_point_id:
            tp = db.query(TestPoint).filter(
                TestPoint.id == case.test_point_id).first()
            case_req = tp.requirement_id if tp else None
        if requirement_id and case_req and case_req != requirement_id:
            raise HTTPException(status_code=400,
                                detail="关联用例不属于所选需求")

    now = datetime.now()
    description = (data.description or "").strip()
    zentao_url = None if data.zentao_url is None else data.zentao_url.strip()
    for d in rows:
        if description:
            d.description = description
        if zentao_url is not None:
            d.zentao_url = zentao_url
        if status:
            d.status = status
        if requirement_id:
            d.requirement_id = requirement_id
            # 切换需求但未指定新的测试点/用例时，清空原有归属避免错配
            if not data.test_point_id and not data.case_id:
                d.test_point_id = None
                d.case_id = None
        if point:
            d.test_point_id = point.id
        if case:
            d.case_id = case.id
        d.updated_at = now
        # 缺陷描述 / 禅道链接与关联执行记录保持同步
        if d.exec_id:
            e = db.query(TestExecution).filter(
                TestExecution.id == d.exec_id).first()
            if e:
                if description:
                    e.bug_no = description
                if zentao_url is not None:
                    e.remark = zentao_url
                e.updated_at = now
    db.commit()
    return {"ok": True, "updated": len(rows)}


@router.post("/bugs/bulk-delete")
def bulk_delete_defects(data: DefectBulkIn,
                        user: User = Depends(require_admin),
                        db: Session = Depends(get_db)):
    """批量删除缺陷（仅管理员）：与单条删除一致，不动执行记录与关联资产"""
    ids = [i for i in (data.ids or []) if i]
    if not ids:
        raise HTTPException(status_code=400, detail="请选择要删除的缺陷")
    rows = db.query(Defect).filter(Defect.id.in_(ids)).all()
    for d in rows:
        db.add(DefectDeletion(exec_id=d.exec_id,
                              description=(d.description or "").strip(),
                              deleted_by=user.id))
        db.delete(d)
    db.commit()
    return {"ok": True, "deleted": len(rows)}


@router.put("/bugs/{defect_id}")
def update_defect(defect_id: int, data: DefectIn,
                  user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """编辑缺陷：描述、状态、禅道链接、关联需求；与执行记录联动"""
    description = (data.description or "").strip()
    if not description:
        raise HTTPException(status_code=400, detail="缺陷描述不能为空")
    d = db.query(Defect).filter(Defect.id == defect_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="缺陷记录不存在")
    status = _check_status(data.status, d.status or "待修复")
    if d.round_id:
        require_iteration(db, user, d.round_id, editable=True)
    elif d.campaign_id:
        require_campaign(db, user, d.campaign_id, editable=True)
    elif user.role != "admin" and d.created_by != user.id:
        raise HTTPException(status_code=403, detail="只能编辑自己登记的缺陷")
    d.description = description
    d.status = status
    if data.zentao_url is not None:
        d.zentao_url = data.zentao_url.strip()
    if data.requirement_id is not None:
        d.requirement_id = data.requirement_id or None
    # 关联测试点 / 关联用例：仅在传入时更新，并按所选需求校验归属
    if data.test_point_id is not None:
        d.test_point_id = None
        if data.test_point_id:
            point = (db.query(TestPoint)
                     .filter(TestPoint.id == data.test_point_id,
                             active_points()).first())
            if not point:
                raise HTTPException(status_code=404, detail="关联测试点不存在")
            if d.requirement_id and point.requirement_id \
                    and point.requirement_id != d.requirement_id:
                raise HTTPException(status_code=400,
                                    detail="关联测试点不属于所选需求")
            d.test_point_id = point.id
            if not d.requirement_id:
                d.requirement_id = point.requirement_id or None
    if data.case_id is not None:
        d.case_id = None
        if data.case_id:
            case = (db.query(TestCase)
                    .filter(TestCase.id == data.case_id,
                            active_cases()).first())
            if not case:
                raise HTTPException(status_code=404, detail="关联用例不存在")
            case_req = case.requirement_id
            if not case_req and case.test_point_id:
                tp = (db.query(TestPoint)
                      .filter(TestPoint.id == case.test_point_id).first())
                case_req = tp.requirement_id if tp else None
            if d.requirement_id and case_req and case_req != d.requirement_id:
                raise HTTPException(status_code=400,
                                    detail="关联用例不属于所选需求")
            d.case_id = case.id
            if not d.requirement_id:
                d.requirement_id = case_req or None
    # 所属版本（所属迭代）可编辑：切换迭代时重建执行记录关联，保证执行统计跟随新版本
    if data.round_id is not None:
        new_round_id = data.round_id or None
        if new_round_id != d.round_id:
            target = (require_iteration(db, user, new_round_id, editable=True)
                      if new_round_id else None)
            target_exec = None
            if target and d.case_id:
                target_exec = db.query(TestExecution).filter(
                    TestExecution.round_id == target.id,
                    TestExecution.case_id == d.case_id).first()
                if target_exec and db.query(Defect).filter(
                        Defect.exec_id == target_exec.id,
                        Defect.id != d.id).first():
                    raise HTTPException(status_code=400,
                                        detail="该用例在此迭代已有缺陷记录，请直接编辑")
            _detach_execution(db, d, user)
            d.round_id = new_round_id
            if target:
                d.campaign_id = target.campaign_id
            if target and d.case_id:
                if not target_exec:
                    link = db.query(IterationCase).filter(
                        IterationCase.round_id == target.id,
                        IterationCase.case_id == d.case_id).first()
                    if not link:
                        db.add(IterationCase(round_id=target.id, case_id=d.case_id))
                    target_exec = TestExecution(
                        round_id=target.id, case_id=d.case_id, result="fail",
                        executor=user.display_name or user.username,
                        exec_date=date.today().isoformat())
                    db.add(target_exec)
                    db.flush()
                d.exec_id = target_exec.id
    d.updated_at = datetime.now()
    if d.exec_id:
        e = db.query(TestExecution).filter(TestExecution.id == d.exec_id).first()
        if e:
            e.bug_no = description
            e.defect_status = status
            # 禅道链接与执行记录备注保持同一内容（双向关联）
            e.remark = d.zentao_url
            e.updated_at = datetime.now()
    db.commit()
    return {"ok": True, "id": d.id, "description": description, "status": status}


@router.delete("/bugs/{defect_id}")
def delete_defect(defect_id: int,
                  user: User = Depends(require_admin),
                  db: Session = Depends(get_db)):
    """删除缺陷（仅管理员）：只删除该条缺陷记录，不动需求/测试点/用例，
    也不修改用例执行结果记录；写入删除标记，避免自动同步把它补建回来"""
    d = db.query(Defect).filter(Defect.id == defect_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="缺陷记录不存在")
    db.add(DefectDeletion(exec_id=d.exec_id,
                          description=(d.description or "").strip(),
                          deleted_by=user.id))
    db.delete(d)
    db.commit()
    return {"ok": True, "id": defect_id}
