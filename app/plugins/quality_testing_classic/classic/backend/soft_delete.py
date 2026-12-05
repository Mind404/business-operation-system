# 软删除与回收站：需求 → 测试点 → 用例整棵子树标记删除、恢复与彻底删除
from datetime import datetime
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from models import (RequirementItem, TestPoint, TestCase, IterationRequirement,
                    IterationCase, TestExecution, CaseReviewer, CaseReviewLog)


def active_requirements():
    return RequirementItem.deleted_at.is_(None)


def active_points():
    return TestPoint.deleted_at.is_(None)


def active_cases():
    return TestCase.deleted_at.is_(None)


def _mark(obj, user_id, now):
    obj.deleted_at = now
    obj.deleted_by = user_id


def _clear(obj):
    obj.deleted_at = None
    obj.deleted_by = None


def _subtree_points(db: Session, req_id: int):
    return db.query(TestPoint).filter(TestPoint.requirement_id == req_id).all()


def _subtree_cases(db: Session, point_ids: list):
    if not point_ids:
        return []
    return db.query(TestCase).filter(TestCase.test_point_id.in_(point_ids)).all()


def _requirement_cases(db: Session, req_id: int, point_ids: list):
    """需求整棵子树下的用例：含直接关联该需求（未关联测试点）的用例"""
    conds = [TestCase.requirement_id == req_id]
    if point_ids:
        conds.append(TestCase.test_point_id.in_(point_ids))
    return db.query(TestCase).filter(or_(*conds)).all()


def soft_delete_requirement(db: Session, req: RequirementItem, user_id: int):
    """需求连同测试点进入回收站；关联用例保留，作为孤用例等待手动关联或删除"""
    now = datetime.now()
    _mark(req, user_id, now)
    points = _subtree_points(db, req.id)
    for p in points:
        if p.deleted_at is None:
            _mark(p, user_id, now)
    return {"requirements": 1, "points": len(points), "cases": 0}


def soft_delete_point(db: Session, point: TestPoint, user_id: int):
    """测试点进入回收站；关联用例保留，作为孤用例等待手动关联或删除"""
    _mark(point, user_id, datetime.now())
    return {"points": 1, "cases": 0}


def soft_delete_case(db: Session, case: TestCase, user_id: int):
    _mark(case, user_id, datetime.now())


def restore_requirement(db: Session, req: RequirementItem):
    """恢复需求及其测试点；关联用例未被删除，恢复后自动重新关联"""
    _clear(req)
    points = _subtree_points(db, req.id)
    for p in points:
        if p.deleted_at is not None:
            _clear(p)
    return {"requirements": 1, "points": len(points), "cases": 0}


def restore_point(db: Session, point: TestPoint):
    _clear(point)
    cases = _subtree_cases(db, [point.id])
    for c in cases:
        if c.deleted_at is not None:
            _clear(c)
    return {"points": 1, "cases": len(cases)}


def restore_case(db: Session, case: TestCase):
    _clear(case)


def _purge_cases(db: Session, cases: list):
    ids = [c.id for c in cases]
    if not ids:
        return
    db.query(TestExecution).filter(TestExecution.case_id.in_(ids)).delete(
        synchronize_session=False)
    db.query(IterationCase).filter(IterationCase.case_id.in_(ids)).delete(
        synchronize_session=False)
    db.query(CaseReviewer).filter(CaseReviewer.case_id.in_(ids)).delete(
        synchronize_session=False)
    db.query(CaseReviewLog).filter(CaseReviewLog.case_id.in_(ids)).delete(
        synchronize_session=False)
    db.query(TestCase).filter(TestCase.id.in_(ids)).delete(synchronize_session=False)


def case_executions_count(db: Session, case_id: int) -> int:
    """用例的执行记录数（彻底删除前的保护校验用）"""
    return (db.query(func.count(TestExecution.id))
            .filter(TestExecution.case_id == case_id).scalar()) or 0


def point_executions_count(db: Session, point_id: int) -> int:
    """测试点下全部用例的执行记录总数（含已软删用例，保护校验用）"""
    return (db.query(func.count(TestExecution.id))
            .join(TestCase, TestExecution.case_id == TestCase.id)
            .filter(TestCase.test_point_id == point_id).scalar()) or 0


def purge_requirement(db: Session, req: RequirementItem):
    """彻底删除需求与测试点；关联用例保留并解除关联，执行记录与评审数据保留"""
    db.query(IterationRequirement).filter(
        IterationRequirement.requirement_id == req.id).delete(
        synchronize_session=False)
    points = _subtree_points(db, req.id)
    cases = _requirement_cases(db, req.id, [p.id for p in points])
    # 需求被彻底删除后用例不再自动删除，仅清空关联变成孤用例
    for c in cases:
        c.requirement_id = None
        c.test_point_id = None
    if points:
        db.query(TestPoint).filter(
            TestPoint.id.in_([p.id for p in points])).delete(
            synchronize_session=False)
    db.query(RequirementItem).filter(RequirementItem.id == req.id).delete(
        synchronize_session=False)
    return {"requirements": 1, "points": len(points), "cases": 0}


def purge_point(db: Session, point: TestPoint):
    cases = _subtree_cases(db, [point.id])
    _purge_cases(db, cases)
    db.query(TestPoint).filter(TestPoint.id == point.id).delete(
        synchronize_session=False)
    return {"points": 1, "cases": len(cases)}


def purge_case(db: Session, case: TestCase):
    _purge_cases(db, [case])
    return {"cases": 1}
