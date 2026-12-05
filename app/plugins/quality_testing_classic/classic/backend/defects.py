# 缺陷库辅助：把执行记录中填写的缺陷同步为独立缺陷记录
from datetime import datetime

from models import Defect, DefectDeletion, Round, TestCase, TestExecution


def sync_defect_from_execution(db, e):
    """执行记录 → 缺陷库：缺陷描述与禅道链接（取自执行记录备注）保持一致。
    执行记录未填写缺陷描述时保留缺陷库原描述，避免清空必填项。"""
    if not e or not e.id:
        return None
    d = db.query(Defect).filter(Defect.exec_id == e.id).first()
    if not d:
        return None
    text = (e.bug_no or "").strip()
    if text:
        d.description = text
    remark = (e.remark or "").strip()
    if (d.zentao_url or "") != remark:
        d.zentao_url = remark
    d.updated_at = datetime.now()
    return d


def sync_execution_defects(db):
    """执行记录中填写的缺陷同步到缺陷库：无对应缺陷时自动补建（幂等）；
    已有对应缺陷时同步描述与禅道链接，避免两处内容不一致。
    管理员删除过的缺陷（exec_id + 描述）不再补建，执行记录保持原样。"""
    linked = {d.exec_id: d for d in db.query(Defect)
              .filter(Defect.exec_id.isnot(None)).all()}
    deleted = {(row.exec_id, (row.description or "").strip())
               for row in db.query(DefectDeletion).all()}
    rows = (db.query(TestExecution)
            .filter(TestExecution.bug_no.isnot(None)).all())
    changed = False
    rounds = {r.id: r for r in db.query(Round).all()} if rows else {}
    case_ids = {e.case_id for e in rows if e.case_id}
    cases = ({c.id: c for c in db.query(TestCase)
              .filter(TestCase.id.in_(case_ids)).all()} if case_ids else {})
    for e in rows:
        text = (e.bug_no or "").strip()
        if not text:
            continue
        if (e.id, text) in deleted:
            continue
        case = cases.get(e.case_id)
        d = linked.get(e.id)
        if d:
            before = (d.description, d.zentao_url or "")
            sync_defect_from_execution(db, e)
            if (d.description, d.zentao_url or "") != before:
                changed = True
            # 旧缺陷/历史数据缺少关联时按用例补齐(已有值不覆盖, 尊重用户手工调整)
            if case:
                if not d.case_id:
                    d.case_id = case.id
                    changed = True
                if not d.requirement_id and case.requirement_id:
                    d.requirement_id = case.requirement_id
                    changed = True
                if not d.test_point_id and case.test_point_id:
                    d.test_point_id = case.test_point_id
                    changed = True
            continue
        r = rounds.get(e.round_id)
        ts = e.updated_at or datetime.now()
        db.add(Defect(campaign_id=r.campaign_id if r else None,
                      round_id=e.round_id, case_id=e.case_id,
                      # 自动关联需求/测试点: 直接取自执行记录对应的用例, 用户无需再到缺陷编辑界面手工关联
                      requirement_id=case.requirement_id if case else None,
                      test_point_id=case.test_point_id if case else None,
                      description=text, zentao_url=(e.remark or "").strip(),
                      status=(e.defect_status or "待修复"),
                      exec_id=e.id, created_at=ts, updated_at=ts))
        changed = True
    if changed:
        db.commit()
