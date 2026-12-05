# 迭代版本：转测单表单、需求覆盖、继承用例、执行结果与转测报告
import html
import json
import os
import shutil
from datetime import date, datetime
from io import BytesIO
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from openpyxl import Workbook
from pydantic import BaseModel
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from database import get_db
from models import (User, Campaign, Round, RequirementItem, IterationRequirement,
                    TestPoint, TestCase, IterationCase, IterationCaseExclusion,
                    TestExecution, TransferOrder, TestReport, ReportDraft,
                    ExecutionAttachment, Defect)
from security import get_current_user, require_admin
from services import (require_iteration, campaign_query, iteration_stats,
                      iteration_dict, scope_requirement_ids, scope_case_ids,
                      manual_case_ids, excluded_case_ids, scope_source_map)
from routers.campaigns import _delete_iteration_data
from defects import sync_defect_from_execution
from soft_delete import active_requirements, active_points, active_cases
import report_parser as rp

router = APIRouter(prefix="/api/rounds", tags=["rounds"])

RESULT_MAP = {
    "pass": "pass", "p": "pass", "通过": "pass", "成功": "pass", "ok": "pass",
    "fail": "fail", "f": "fail", "未通过": "fail", "失败": "fail", "不通过": "fail",
    "blocked": "blocked", "b": "blocked", "阻塞": "blocked", "阻塞中": "blocked",
    "notrun": "notrun", "未执行": "notrun", "不适用": "notrun", "": "notrun",
}


class OrderIn(BaseModel):
    software_version: str = ""
    hw_sn: str = ""
    download_url: str = ""
    product_manager: str = ""
    test_manager: str = ""
    new_features: str = ""
    new_feature_req_ids: list[int] = []
    regression_defects: str = ""
    regression_defect_nos: list[str] = []
    basic_features: str = ""
    basic_feature_req_ids: list[int] = []
    focus_points: str = ""


# 转测单字段与 Excel 行标签（导出用）
ORDER_FIELDS = (
    ("software_version", "软件版本"),
    ("hw_sn", "硬件型号"),
    ("download_url", "获取链接"),
    ("product_manager", "产品经理"),
    ("test_manager", "测试经理"),
    ("new_features", "新增设计"),
    ("regression_defects", "回归缺陷"),
    ("basic_features", "基线功能"),
    ("focus_points", "重点关注"),
)


class CaseSelectIn(BaseModel):
    selected: bool = True


class CaseBulkRemoveIn(BaseModel):
    """批量移出执行列表：隐藏所选用例，无用例遗留的人工需求同步移出范围"""
    case_ids: list[int] = []


class ExecutionIn(BaseModel):
    result: str = ""
    bug_no: str = ""
    remark: str = ""


class ExecutionBulkIn(BaseModel):
    """按 case_id 列表批量更新执行结果；空字段表示不改"""
    case_ids: list[int]
    result: str | None = None          # pass / fail / blocked / notrun
    executor: str | None = None
    exec_date: str | None = None       # YYYY-MM-DD，空则自动填今天
    bug_no: str | None = None
    remark: str | None = None


def normalize_result(value: str) -> str:
    return RESULT_MAP.get((value or "").strip().lower(), "notrun")


def _order_dict(o: TransferOrder):
    if not o:
        return None
    try:
        ids = [int(x) for x in json.loads(o.new_feature_req_ids or "[]")]
    except (ValueError, TypeError):
        ids = []
    try:
        basic_ids = [int(x) for x in json.loads(o.basic_feature_req_ids or "[]")]
    except (ValueError, TypeError):
        basic_ids = []
    try:
        defect_nos = [str(x) for x in json.loads(o.regression_defect_nos or "[]")]
    except (ValueError, TypeError):
        defect_nos = []
    return {
        "software_version": o.software_version, "hw_sn": o.hw_sn,
        "download_url": o.download_url,
        "product_manager": o.product_manager, "test_manager": o.test_manager,
        "new_features": o.new_features,
        "new_feature_req_ids": ids,
        "regression_defects": o.regression_defects,
        "regression_defect_nos": defect_nos,
        "basic_features": o.basic_features,
        "basic_feature_req_ids": basic_ids,
        "focus_points": o.focus_points,
        "updated_at": str(o.updated_at or ""),
    }


REPORT_FORM_FIELDS = ("report_title", "product_name", "writer", "reviewer",
                      "approver", "env_desc", "conclusion", "risks", "remark")


def _report_form_dict(db: Session, round_id: int):
    """已保存的测试报告模板变量草稿；未保存过时返回 None"""
    d = db.query(ReportDraft).filter(ReportDraft.round_id == round_id).first()
    if not d:
        return None
    out = {f: (getattr(d, f) or "") for f in REPORT_FORM_FIELDS}
    out["updated_at"] = str(d.updated_at or "")
    return out


def _bug_pool(db: Session, campaign_id: int):
    """本任务缺陷库：以缺陷库（本任务 + 未归属任务的全局缺陷）为主，
    兼容历史执行记录中手填的缺陷编号。键为缺陷描述（与前端下拉取值一致）。"""
    if not campaign_id:
        return {}
    pool = {}
    rows = (db.query(Defect.description, TestCase.title)
            .outerjoin(TestCase, Defect.case_id == TestCase.id)
            .filter(or_(Defect.campaign_id == campaign_id,
                        Defect.campaign_id.is_(None)))
            .order_by(Defect.id).all())
    for desc, title in rows:
        if desc and desc not in pool:
            pool[desc] = title or ""
    rows = (db.query(TestExecution.bug_no, TestCase.title)
            .join(TestCase, TestExecution.case_id == TestCase.id)
            .filter(TestCase.campaign_id == campaign_id, active_cases(),
                    TestExecution.bug_no != "")
            .order_by(TestExecution.bug_no, TestExecution.id).all())
    for bug_no, title in rows:
        if bug_no not in pool:
            pool[bug_no] = title
    return pool


def _order_scope_text(db: Session, order, campaign_id: int) -> dict:
    """转测单三项内容的展示文本：手动填写的文本 + 下拉勾选的条目。
    两者独立保存；导出/报告需要完整信息时在此合并展示，不回写数据库。"""
    if not order:
        return {"new_features": "", "regression_defects": "",
                "basic_features": ""}
    reqs = {i.id: i for i in db.query(RequirementItem)
            .filter(active_requirements()).all()}

    def ids_text(raw):
        try:
            ids = json.loads(raw or "[]")
        except (ValueError, TypeError):
            return ""
        return "；".join(f"{reqs[i].code} {reqs[i].title}".strip()
                        for i in ids if i in reqs)

    def nos_text(raw):
        try:
            nos = json.loads(raw or "[]")
        except (ValueError, TypeError):
            return ""
        pool = _bug_pool(db, campaign_id)
        return "；".join(f"{n} {pool[n]}".strip() for n in nos if n in pool)

    def merge(text, extra, label):
        # 手动填写的分领域内容在前，下拉勾选内容单独成段，避免看起来属于最后一个领域
        text = (text or "").strip()
        if text and extra:
            return f"{text}\n【{label}】\n{extra}"
        return text or extra

    return {
        "new_features": merge(order.new_features,
                              ids_text(order.new_feature_req_ids), "需求库勾选"),
        "regression_defects": merge(order.regression_defects,
                                    nos_text(order.regression_defect_nos), "缺陷库勾选"),
        "basic_features": merge(order.basic_features,
                                ids_text(order.basic_feature_req_ids), "需求库勾选"),
    }


def _safe_name(name: str) -> str:
    bad = '\\/:*?"<>|'
    return "".join("_" if c in bad else c for c in name).strip() or "附件"


def _attachment_dict(a: ExecutionAttachment) -> dict:
    return {
        "id": a.id,
        "file_name": a.file_name or "",
        "original_name": a.original_name or "",
        "size": a.size or 0,
        "created_at": a.created_at.isoformat() if a.created_at else "",
    }


def _list_execution_attachments(db, exec_id: int) -> list[ExecutionAttachment]:
    rows = (db.query(ExecutionAttachment).filter(
        ExecutionAttachment.exec_id == exec_id)
        .order_by(ExecutionAttachment.id).all())
    if rows:
        return rows
    # 历史迁移兜底：TestExecution 仍有 attachment_path，但 ExecutionAttachment 表空
    e = db.query(TestExecution).filter(TestExecution.id == exec_id).first()
    if e and e.attachment_path:
        a = ExecutionAttachment(
            exec_id=exec_id,
            file_name=e.attachment_name or e.attachment_path,
            original_name=e.attachment_name or e.attachment_path,
            stored_name=e.attachment_path, size=0,
            created_at=e.updated_at or datetime.now(),
        )
        db.add(a); db.commit()
        return [a]
    return []


def _rename_suffix(exec_id: int, total: int, index: int, title: str, ext: str) -> str:
    """按「用例名称-结果证明_N.ext」自动重命名"""
    stem = _safe_name(title or "用例")
    if total == 1:
        return f"{stem}-结果证明{ext}"
    return f"{stem}-结果证明_{index}{ext}"


def _execution_dict(e: TestExecution, attachments=None):
    if not e:
        return None
    if attachments is None:
        attachments = []
    return {
        "result": e.result, "actual": e.actual, "executor": e.executor,
        "exec_date": e.exec_date, "bug_no": e.bug_no, "remark": e.remark,
        # 历史兼容字段：取附件列表首个
        "attachment_name": (attachments[0]["file_name"] if attachments else "")
                           or e.attachment_name or "",
        "attachments": attachments,
        "updated_at": str(e.updated_at or ""),
    }


@router.get("")
def list_rounds(campaign_id: int = None,
                user: User = Depends(get_current_user),
                db: Session = Depends(get_db)):
    campaigns = campaign_query(db, user).all()
    ids = [c.id for c in campaigns]
    if campaign_id:
        ids = [i for i in ids if i == campaign_id]
    if not ids:
        return []
    rounds = (db.query(Round).filter(Round.campaign_id.in_(ids))
              .order_by(Round.iteration_no, Round.id).all())
    name_map = {c.id: c.name for c in campaigns}
    creator_map = {u.id: u.display_name for u in db.query(User).all()}
    out = []
    for r in rounds:
        item = iteration_dict(db, r, creator_map.get(r.created_by, ""))
        item["campaign_id"] = r.campaign_id
        item["campaign_name"] = name_map.get(r.campaign_id, "")
        out.append(item)
    return out


@router.get("/{round_id}")
def round_detail(round_id: int, user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    r = require_iteration(db, user, round_id)
    campaign = (db.query(Campaign).filter(Campaign.id == r.campaign_id).first()
                if r.campaign_id else None)
    creator = db.query(User).filter(User.id == r.created_by).first()
    order = db.query(TransferOrder).filter(TransferOrder.round_id == r.id).first()

    # 需求/测试点/用例跨 campaign 共用，全库加载
    reqs = (db.query(RequirementItem)
            .filter(active_requirements())
            .order_by(RequirementItem.id).all())
    auto_ids, manual_ids, scope_ids = scope_requirement_ids(db, r)
    src_map = scope_source_map(db, r)
    point_counts = {}
    case_counts = {}
    for pid, cnt in db.query(TestPoint.requirement_id, func.count()) \
            .filter(active_points()) \
            .group_by(TestPoint.requirement_id).all():
        point_counts[pid] = cnt
    # 需求下用例数：直接关联需求 + 经测试点关联，同一用例按需求去重
    linked = set()
    for rid, cid in db.query(TestCase.requirement_id, TestCase.id) \
            .filter(TestCase.requirement_id.isnot(None), active_cases()).all():
        linked.add((rid, cid))
    for rid, cid in db.query(TestPoint.requirement_id, TestCase.id) \
            .join(TestCase, TestCase.test_point_id == TestPoint.id) \
            .filter(active_points(), active_cases()).all():
        linked.add((rid, cid))
    for rid, _cid in linked:
        case_counts[rid] = case_counts.get(rid, 0) + 1

    return {
        "id": r.id, "name": r.name, "version_no": r.version_no,
        "iteration_no": r.iteration_no, "is_release": bool(r.is_release),
        "start_date": r.start_date, "end_date": r.end_date,
        "created_at": str(r.created_at or ""),
        "creator": creator.display_name if creator else "",
        "campaign_id": r.campaign_id,
        "campaign_name": campaign.name if campaign else "",
        "campaign_status": campaign.status if campaign else "",
        "archived": bool(campaign and campaign.status == "archived"),
        "writable": bool(not campaign or campaign.status != "archived"),
        "can_edit_version": bool(campaign and campaign.status != "archived" and (
            user.role == "admin" or (
                user.role == "user" and campaign.created_by == user.id))),
        "status": iteration_dict(db, r)["status"],
        "order": _order_dict(order),
        "report_form": _report_form_dict(db, r.id),
        "requirements": [{
            "id": i.id, "code": i.code, "title": i.title,
            "description": i.description or "", "acceptance": i.acceptance or "",
            "priority": i.priority, "req_type": i.req_type or "", "source": i.source or "",
            "system_type": i.system_type or "",
            "module": i.module or "", "developer": i.developer or "", "tester": i.tester or "",
            "in_scope": i.id in scope_ids,
            "covered": i.id in scope_ids,
            "scope_source": src_map.get(i.id, "manual" if i.id in manual_ids else ""),
            "test_point_count": point_counts.get(i.id, 0),
            "case_count": case_counts.get(i.id, 0),
        } for i in reqs],
        **iteration_stats(db, r),
    }


class RoundBasicIn(BaseModel):
    campaign_id: int = None        # 所属任务（变更即迁移迭代）
    version_no: str = None         # 迭代版本号
    name: str = None               # 迭代目标
    start_date: str = None
    end_date: str = None


@router.put("/{round_id}")
def update_round(round_id: int, data: RoundBasicIn,
                 user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    """编辑迭代基础信息：所属任务 / 版本号 / 迭代目标 / 迭代周期"""
    r = require_iteration(db, user, round_id, editable=True)
    version_no = None
    if data.version_no is not None:
        campaign = (db.query(Campaign).filter(Campaign.id == r.campaign_id).first()
                    if r.campaign_id else None)
        if user.role != "admin" and (
                user.role != "user" or not campaign or campaign.created_by != user.id):
            raise HTTPException(status_code=403,
                                detail="只有管理员或任务创建人可以修改迭代版本号")
        version_no = data.version_no.strip()
        if not version_no:
            raise HTTPException(status_code=400, detail="请填写迭代版本号")
    if data.name is not None:
        name = data.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="迭代目标不能为空")
        r.name = name
    if data.start_date is not None:
        r.start_date = data.start_date.strip()
    if data.end_date is not None:
        r.end_date = data.end_date.strip()
    if data.campaign_id is not None and data.campaign_id != r.campaign_id:
        target = campaign_query(db, user).filter(Campaign.id == data.campaign_id).first()
        if not target:
            raise HTTPException(status_code=404, detail="目标任务不存在")
        if target.status == "archived":
            raise HTTPException(status_code=400, detail="目标任务已归档，不能迁入")
        # 已继承用例或产生执行记录的迭代禁止跨任务迁移，避免悬空引用
        if db.query(IterationCase).filter(IterationCase.round_id == r.id).count() or \
                db.query(TestExecution).filter(TestExecution.round_id == r.id).count():
            raise HTTPException(status_code=400,
                                detail="迭代已继承用例或产生执行记录，不允许变更所属任务")
        r.campaign_id = target.id
        # 原任务的需求范围引用随之失效，清空（需求属于原任务）
        db.query(IterationRequirement).filter(
            IterationRequirement.round_id == r.id).delete()
        order = db.query(TransferOrder).filter(TransferOrder.round_id == r.id).first()
        if order:
            order.new_feature_req_ids = "[]"
    if version_no is not None:
        exists = db.query(Round).filter(Round.campaign_id == r.campaign_id,
                                        Round.version_no == version_no,
                                        Round.id != r.id).first()
        if exists:
            raise HTTPException(status_code=400, detail="该版本号已存在于本任务")
        r.version_no = version_no
    db.commit()
    return {"ok": True, "campaign_id": r.campaign_id}


@router.put("/{round_id}/order")
def save_order(round_id: int, data: OrderIn, user: User = Depends(get_current_user),
               db: Session = Depends(get_db)):
    """保存转测单：全部登录用户均可编辑保存，仅归档迭代保持只读"""
    r = require_iteration(db, user, round_id)
    campaign = db.query(Campaign).filter(Campaign.id == r.campaign_id).first()
    if campaign and campaign.status == "archived":
        raise HTTPException(status_code=403, detail="迭代已归档，转测单只读")
    order = db.query(TransferOrder).filter(TransferOrder.round_id == r.id).first()
    if not order:
        order = TransferOrder(round_id=r.id)
        db.add(order)
    for field in ("software_version", "hw_sn", "download_url",
                  "product_manager", "test_manager", "focus_points"):
        value = getattr(data, field)
        setattr(order, field, value.strip() if field in (
            "software_version", "hw_sn", "download_url",
            "product_manager", "test_manager") else value)
    # 下拉勾选与文本输入相互独立：勾选项仅用于测试范围自动关联，不回填文本框
    pool = {i.id: i for i in db.query(RequirementItem)
            .filter(active_requirements()).all()}
    ids = [i for i in data.new_feature_req_ids if i in pool]
    order.new_feature_req_ids = json.dumps(ids)
    order.new_features = data.new_features.strip()
    basic_ids = []
    for i in data.basic_feature_req_ids:
        if i in pool and i not in basic_ids:
            basic_ids.append(i)
    order.basic_feature_req_ids = json.dumps(basic_ids)
    order.basic_features = data.basic_features.strip()
    bugs = _bug_pool(db, r.campaign_id)
    nos = []
    for n in data.regression_defect_nos:
        n = (n or "").strip()
        if n and n in bugs and n not in nos:
            nos.append(n)
    order.regression_defect_nos = json.dumps(nos, ensure_ascii=False)
    order.regression_defects = data.regression_defects.strip()
    order.updated_by = user.id
    order.updated_at = datetime.now()
    db.commit()
    return {"ok": True}


@router.get("/{round_id}/order/export")
def export_order(round_id: int, user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    r = require_iteration(db, user, round_id)
    order = db.query(TransferOrder).filter(TransferOrder.round_id == r.id).first()
    wb = Workbook()
    ws = wb.active
    ws.title = "转测单"
    ws.append(["字段", "内容"])
    # 三项内容展示：手动文本 + 下拉勾选条目合并（数据库中两者独立保存）
    scope_text = _order_scope_text(db, order, r.campaign_id)
    for field, label in ORDER_FIELDS:
        value = scope_text.get(field, getattr(order, field, "") if order else "")
        ws.append([label, value or ""])
    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 60
    for row in ws.iter_rows(min_row=1, max_row=ws.max_row, min_col=1, max_col=2):
        for cell in row:
            cell.alignment = cell.alignment.copy(wrap_text=True, vertical="top")
    ws["A1"].font = ws["B1"].font = ws["A1"].font.copy(bold=True)
    buf = BytesIO()
    wb.save(buf)
    name = (r.version_no or f"round{round_id}").replace("/", "-")
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":
                 f"attachment; filename=transfer_order_{name}.xlsx"},
    )


@router.get("/{round_id}/cases")
def iteration_cases(round_id: int, keyword: str = None, module: str = None,
                    result: str = None, selected: str = None,
                    user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    r = require_iteration(db, user, round_id)
    # 测试资产跨 campaign 共用，用例 / 测试点 / 需求全库加载
    q = db.query(TestCase).filter(active_cases())
    if module:
        q = q.filter(TestCase.module == module)
    if keyword:
        kw = f"%{keyword}%"
        q = q.filter((TestCase.code.like(kw)) | (TestCase.title.like(kw)) |
                     (TestCase.steps.like(kw)) | (TestCase.expected.like(kw)))
    cases = q.order_by(TestCase.id).all()

    point_map = {p.id: p for p in db.query(TestPoint)
                 .filter(active_points()).all()}
    req_map = {i.id: i for i in db.query(RequirementItem)
               .filter(active_requirements()).all()}
    auto_ids, manual_ids, scope_ids = scope_requirement_ids(db, r)
    src_map = scope_source_map(db, r)
    selected_ids = manual_case_ids(db, r, scope_ids)
    auto_case_ids = scope_case_ids(db, r, scope_ids)
    excluded_ids = excluded_case_ids(db, r)
    exec_map = {e.case_id: e for e in db.query(TestExecution)
                .filter(TestExecution.round_id == r.id).all()}

    out = []
    exec_ids = [e.id for e in exec_map.values()]
    att_map = {}
    if exec_ids:
        att_rows = (db.query(ExecutionAttachment).filter(
            ExecutionAttachment.exec_id.in_(exec_ids))
            .order_by(ExecutionAttachment.id).all())
        for a in att_rows:
            att_map.setdefault(a.exec_id, []).append(_attachment_dict(a))
    # 迁移历史单附件：没有 ExecutionAttachment 但有 attachment_path 的
    missing = [e for e in exec_map.values()
               if e.id not in att_map and (e.attachment_path or "").strip()]
    if missing:
        for e in missing:
            att_map[e.id] = [{
                "id": None,
                "file_name": e.attachment_name or os.path.basename(e.attachment_path),
                "original_name": e.attachment_name or os.path.basename(e.attachment_path),
                "size": 0,
                "created_at": e.updated_at.isoformat() if e.updated_at else "",
                "_legacy_stored": e.attachment_path,
            }]
    for x in cases:
        point = point_map.get(x.test_point_id)
        req_id = x.requirement_id if x.requirement_id is not None \
            else (point.requirement_id if point else None)
        req = req_map.get(req_id)
        execution = exec_map.get(x.id)
        in_scope = bool(req and req.id in scope_ids)
        manual = x.id in selected_ids
        row = {
            "id": x.id, "code": x.code, "title": x.title, "priority": x.priority,
            "case_type": x.case_type, "test_env": x.test_env, "module": x.module,
            "precondition": x.precondition, "steps": x.steps, "expected": x.expected,
            "test_point_id": x.test_point_id,
            "test_point_code": point.code if point else "",
            "test_point_title": point.title if point else "",
            "requirement_id": req.id if req else None,
            "requirement_code": req.code if req else "",
            "requirement_title": req.title if req else "",
            "requirement_source": req.source or "" if req else "",
            "requirement_system_type": (req.system_type or "") if req else "",
            "requirement_covered": in_scope,
            "in_scope": in_scope,
            "manual": manual,
            "scope_source": (src_map.get(req.id,
                                         "manual" if req.id in manual_ids else "")
                             if req else ""),
            "selected": (in_scope or manual or x.id in auto_case_ids)
                        and x.id not in excluded_ids,
            "excluded": x.id in excluded_ids,
            "execution": _execution_dict(execution,
                                         att_map.get(execution.id, []) if execution else []),
        }
        if selected == "1" and not row["selected"]:
            continue
        if result:
            if not row["execution"] or row["execution"]["result"] != result:
                continue
        out.append(row)
    return out


@router.put("/{round_id}/cases/{case_id}")
def select_case(round_id: int, case_id: int, data: CaseSelectIn,
                user: User = Depends(get_current_user),
                db: Session = Depends(get_db)):
    r = require_iteration(db, user, round_id, editable=True)
    # 跨 campaign 共用用例：不再限定 TestCase.campaign_id
    case = db.query(TestCase).filter(TestCase.id == case_id,
                                     active_cases()).first()
    if not case:
        raise HTTPException(status_code=404, detail="用例不存在")
    if data.selected:
        # 勾选/恢复用例：若其所属需求不在测试范围，则将需求一并增补进范围
        point = db.query(TestPoint).filter(TestPoint.id == case.test_point_id,
                                           active_points()).first()
        req_id = case.requirement_id if case.requirement_id is not None \
            else (point.requirement_id if point else None)
        if req_id:
            _, _, scope_ids = scope_requirement_ids(db, r)
            if req_id not in scope_ids:
                db.add(IterationRequirement(round_id=r.id,
                                            requirement_id=req_id,
                                            covered=True))
        # 清除单条排除记录，恢复执行列表展示
        db.query(IterationCaseExclusion).filter(
            IterationCaseExclusion.round_id == r.id,
            IterationCaseExclusion.case_id == case.id).delete(
            synchronize_session=False)
        db.commit()
    else:
        # 移出用例：仅隐藏本条用例，同需求下其他用例不受影响；
        # 若该需求是随用例人工纳入范围的且已无遗留用例，则一并移出范围
        exists = db.query(IterationCaseExclusion).filter(
            IterationCaseExclusion.round_id == r.id,
            IterationCaseExclusion.case_id == case.id).first()
        if not exists:
            db.add(IterationCaseExclusion(round_id=r.id, case_id=case.id))
        _prune_manual_requirements(db, r, {case.id})
        db.commit()
    return {"ok": True}


def _requirement_ids_of_cases(db: Session, case_ids):
    """用例 -> 所属需求（直接关联优先，未填需求时回退到测试点所属需求）"""
    point_req = {x[0]: x[1] for x in db.query(TestPoint.id, TestPoint.requirement_id)
                 .filter(active_points()).all()}
    out = {}
    for c in db.query(TestCase).filter(TestCase.id.in_(case_ids),
                                       active_cases()).all():
        rid = (c.requirement_id if c.requirement_id is not None
               else point_req.get(c.test_point_id))
        if rid:
            out.setdefault(rid, set()).add(c.id)
    return out


def _case_ids_of_requirement(db: Session, requirement_id: int) -> set:
    """需求下全部有效用例（直接关联需求 + 经测试点关联）"""
    point_ids = [x[0] for x in db.query(TestPoint.id)
                 .filter(TestPoint.requirement_id == requirement_id,
                         active_points()).all()]
    conds = [TestCase.requirement_id == requirement_id]
    if point_ids:
        conds.append(TestCase.test_point_id.in_(point_ids))
    return {x[0] for x in db.query(TestCase.id)
            .filter(or_(*conds), active_cases()).all()}


def _prune_manual_requirements(db: Session, r, removed_case_ids):
    """移出用例后回收范围：人工纳入范围内、且已无遗留用例的需求一并移出。
    转测单自动带入（新增设计/基线功能/回归缺陷）的需求不受影响。"""
    db.flush()
    auto_ids, _, _ = scope_requirement_ids(db, r)
    affected = _requirement_ids_of_cases(db, removed_case_ids)
    if not affected:
        return
    req_cases = {rid: _case_ids_of_requirement(db, rid) for rid in affected}
    all_case_ids = set().union(*req_cases.values())
    excluded = {x[0] for x in db.query(IterationCaseExclusion.case_id)
                .filter(IterationCaseExclusion.round_id == r.id,
                        IterationCaseExclusion.case_id.in_(all_case_ids)).all()}
    for rid, case_ids in req_cases.items():
        if rid in auto_ids:
            continue
        if case_ids - excluded:      # 仍有遗留用例，需求保留在测试范围
            continue
        db.query(IterationRequirement).filter(
            IterationRequirement.round_id == r.id,
            IterationRequirement.requirement_id == rid).delete(
            synchronize_session=False)


@router.post("/{round_id}/cases/remove")
def remove_cases(round_id: int, data: CaseBulkRemoveIn,
                 user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    """批量移出用例：仅隐藏选中的用例，同需求下未选中的用例不受影响。
    若某个需求是随用例一并人工纳入范围的，且移出后已无任何遗留用例，
    则同步将该需求移出测试范围；转测单自动带入的需求不受影响。"""
    r = require_iteration(db, user, round_id, editable=True)
    ids = list(dict.fromkeys(data.case_ids))
    if not ids:
        raise HTTPException(status_code=400, detail="请选择要移出的用例")
    valid_ids = {x[0] for x in db.query(TestCase.id)
                 .filter(TestCase.id.in_(ids), active_cases()).all()}
    if not valid_ids:
        raise HTTPException(status_code=404, detail="用例不存在")
    existing = {x[0] for x in db.query(IterationCaseExclusion.case_id)
                .filter(IterationCaseExclusion.round_id == r.id,
                        IterationCaseExclusion.case_id.in_(valid_ids)).all()}
    removed = 0
    for cid in valid_ids:
        if cid not in existing:
            db.add(IterationCaseExclusion(round_id=r.id, case_id=cid))
            removed += 1
    # 需求回收：人工纳入范围内、且移出后已无用例的需求一并移出范围
    _prune_manual_requirements(db, r, valid_ids)
    db.commit()
    return {"ok": True, "removed": removed, "skipped": len(ids) - len(valid_ids)}


@router.put("/{round_id}/executions/{case_id}")
def save_execution(round_id: int, case_id: int, data: ExecutionIn,
                   user: User = Depends(require_admin),
                   db: Session = Depends(get_db)):
    r = require_iteration(db, user, round_id)
    # 跨 campaign 共用用例
    case = db.query(TestCase).filter(TestCase.id == case_id,
                                     active_cases()).first()
    if not case:
        raise HTTPException(status_code=404, detail="用例不存在")
    result = (data.result or "").strip()
    if result not in ("pass", "fail", "blocked", "notrun"):
        raise HTTPException(status_code=400,
                            detail="执行结果只能选择 PASS、FAIL、BLOCK 或 UNEXECUTED")
    link = db.query(IterationCase).filter(
        IterationCase.round_id == r.id, IterationCase.case_id == case_id).first()
    if not link:
        db.add(IterationCase(round_id=r.id, case_id=case_id))
    e = db.query(TestExecution).filter(
        TestExecution.round_id == r.id, TestExecution.case_id == case_id).first()
    if not e:
        e = TestExecution(round_id=r.id, case_id=case_id)
        db.add(e)
    e.result = result
    e.bug_no = data.bug_no.strip()
    e.remark = data.remark
    # 执行人 / 执行日期由系统生成，不接受手工输入
    e.executor = user.display_name or user.username
    e.exec_date = date.today().isoformat()
    e.updated_at = datetime.now()
    db.flush()
    # 缺陷库中已关联的缺陷同步描述与禅道链接（备注）
    sync_defect_from_execution(db, e)
    db.commit()
    return {"ok": True, "result": result, "executor": e.executor,
            "exec_date": e.exec_date}


from storage_paths import UPLOAD_DIR

EXEC_UPLOAD_DIR = os.path.join(UPLOAD_DIR, "executions")

# 一键生成的测试报告落盘目录，供迭代列表按「最新报告」链接回看
REPORT_UPLOAD_DIR = os.path.join(UPLOAD_DIR, "reports")


@router.post("/{round_id}/executions/{case_id}/attachment")
async def upload_attachment(round_id: int, case_id: int,
                             files: list[UploadFile] = File(...),
                             user: User = Depends(require_admin),
                             db: Session = Depends(get_db)):
    """多文件上传：保存后按「用例名称-结果证明_N.ext」重命名；也保留单文件兼容"""
    r = require_iteration(db, user, round_id)
    case = db.query(TestCase).filter(TestCase.id == case_id,
                                     active_cases()).first()
    if not case:
        raise HTTPException(status_code=404, detail="用例不存在")
    e = db.query(TestExecution).filter(
        TestExecution.round_id == r.id, TestExecution.case_id == case_id).first()
    if not e:
        raise HTTPException(status_code=400, detail="请先保存执行结果再上传原始记录")
    if not files:
        raise HTTPException(status_code=400, detail="请至少上传一个文件")
    os.makedirs(EXEC_UPLOAD_DIR, exist_ok=True)

    total = len(files)
    saved_rows = []
    for idx, file in enumerate(files, start=1):
        raw_name = os.path.basename(file.filename or "record")
        ext = os.path.splitext(raw_name)[1][:20] or ".bin"
        stored = f"r{r.id}_c{case_id}_{int(datetime.now().timestamp())}_{idx}{ext}"
        chunk = await file.read()
        size = len(chunk)
        with open(os.path.join(EXEC_UPLOAD_DIR, stored), "wb") as fout:
            fout.write(chunk)
        new_name = _rename_suffix(e.id, total, idx, case.title, ext)
        a = ExecutionAttachment(
            exec_id=e.id, file_name=new_name, original_name=raw_name,
            stored_name=stored, size=size,
        )
        db.add(a)
        saved_rows.append((a, stored, raw_name))

    # TestExecution.attachment_path / attachment_name 仅保留为历史兼容：
    # 指向最早一个附件
    if saved_rows:
        first = saved_rows[0][0]
        if not (e.attachment_path or "").strip():
            e.attachment_path = first.stored_name
            e.attachment_name = first.file_name
        e.updated_at = datetime.now()
    db.commit()
    return {
        "ok": True,
        "saved": [_attachment_dict(a) for a, _, _ in saved_rows],
        "total": total,
    }


@router.get("/{round_id}/executions/{case_id}/attachments")
def list_execution_attachments(round_id: int, case_id: int,
                               user: User = Depends(get_current_user),
                               db: Session = Depends(get_db)):
    """返回该执行记录下所有附件（含历史单附件兜底）"""
    r = require_iteration(db, user, round_id)
    case = db.query(TestCase).filter(TestCase.id == case_id,
                                     active_cases()).first()
    if not case:
        raise HTTPException(status_code=404, detail="用例不存在")
    e = db.query(TestExecution).filter(
        TestExecution.round_id == r.id, TestExecution.case_id == case_id).first()
    if not e:
        raise HTTPException(status_code=400, detail="尚未保存执行结果")
    atts = _list_execution_attachments(db, e.id)
    return [_attachment_dict(a) for a in atts]


@router.get("/attachments/{attachment_id}/download")
def download_execution_attachment(attachment_id: int,
                                  user: User = Depends(get_current_user),
                                  db: Session = Depends(get_db)):
    """按附件 id 下载，同时校验附件归属的迭代用户有权访问"""
    a = db.query(ExecutionAttachment).filter(ExecutionAttachment.id == attachment_id).first()
    if not a:
        # 历史路径：直接用 TestExecution 字段兜底
        return _download_legacy_attachment_fallback(attachment_id, user, db)
    e = db.query(TestExecution).filter(TestExecution.id == a.exec_id).first()
    if not e:
        raise HTTPException(status_code=404, detail="附件归属的执行记录不存在")
    r = require_iteration(db, user, e.round_id)
    path = os.path.join(EXEC_UPLOAD_DIR, a.stored_name)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="附件文件已丢失")
    return FileResponse(path, filename=a.file_name or os.path.basename(a.stored_name))


def _download_legacy_attachment_fallback(attachment_id: int, user, db):
    # 历史：attachment_id 实际上是 test_executions.id
    e = db.query(TestExecution).filter(TestExecution.id == attachment_id).first()
    if not e or not e.attachment_path:
        raise HTTPException(status_code=404, detail="附件不存在")
    r = require_iteration(db, user, e.round_id)
    path = os.path.join(EXEC_UPLOAD_DIR, e.attachment_path)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="附件文件已丢失")
    return FileResponse(path, filename=e.attachment_name or e.attachment_path)


@router.delete("/attachments/{attachment_id}")
def remove_execution_attachment(attachment_id: int,
                                user: User = Depends(require_admin),
                                db: Session = Depends(get_db)):
    """删除单个附件；如果是历史迁移行（id 为 None）则通过 TestExecution.attachment_path 删除"""
    a = db.query(ExecutionAttachment).filter(ExecutionAttachment.id == attachment_id).first()
    if not a:
        raise HTTPException(status_code=404, detail="附件不存在")
    e = db.query(TestExecution).filter(TestExecution.id == a.exec_id).first()
    if not e:
        raise HTTPException(status_code=404, detail="附件归属的执行记录不存在")
    r = require_iteration(db, user, e.round_id, editable=True)
    path = os.path.join(EXEC_UPLOAD_DIR, a.stored_name)
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
    db.delete(a)
    # 如果删的是 TestExecution.attachment_path 指向的那个，清空并取下一个
    if e.attachment_path == a.stored_name:
        next_att = (db.query(ExecutionAttachment).filter(
            ExecutionAttachment.exec_id == e.id)
            .order_by(ExecutionAttachment.id).first())
        if next_att:
            e.attachment_path = next_att.stored_name
            e.attachment_name = next_att.file_name
        else:
            e.attachment_path = ""
            e.attachment_name = ""
        e.updated_at = datetime.now()
    db.commit()
    return {"ok": True}


# 保留旧路由的兼容实现（单文件 / 全删除），调用新逻辑
@router.get("/{round_id}/executions/{case_id}/attachment")
def download_attachment(round_id: int, case_id: int,
                        user: User = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    r = require_iteration(db, user, round_id)
    e = db.query(TestExecution).filter(
        TestExecution.round_id == r.id, TestExecution.case_id == case_id).first()
    if not e or not e.attachment_path:
        raise HTTPException(status_code=404, detail="附件不存在")
    path = os.path.join(EXEC_UPLOAD_DIR, e.attachment_path)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="附件文件已丢失")
    return FileResponse(path, filename=e.attachment_name or e.attachment_path)


@router.delete("/{round_id}/executions/{case_id}/attachment")
def remove_attachment(round_id: int, case_id: int,
                      user: User = Depends(require_admin),
                      db: Session = Depends(get_db)):
    """一键删除该执行记录的所有附件（历史兼容旧的单附件移除）"""
    r = require_iteration(db, user, round_id, editable=True)
    case = db.query(TestCase).filter(TestCase.id == case_id,
                                     active_cases()).first()
    if not case:
        raise HTTPException(status_code=404, detail="用例不存在")
    e = db.query(TestExecution).filter(
        TestExecution.round_id == r.id, TestExecution.case_id == case_id).first()
    if not e:
        return {"ok": True}
    atts = db.query(ExecutionAttachment).filter(
        ExecutionAttachment.exec_id == e.id).all()
    removed = 0
    for a in atts:
        try:
            path = os.path.join(EXEC_UPLOAD_DIR, a.stored_name)
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
        db.delete(a)
        removed += 1
    # 历史兜底：没 ExecutionAttachment 行但有 attachment_path
    if removed == 0 and (e.attachment_path or "").strip():
        try:
            path = os.path.join(EXEC_UPLOAD_DIR, e.attachment_path)
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
    e.attachment_name = ""
    e.attachment_path = ""
    e.updated_at = datetime.now()
    db.commit()
    return {"ok": True}


@router.post("/{round_id}/executions/bulk")
def bulk_executions(round_id: int, data: ExecutionBulkIn,
                    user: User = Depends(require_admin),
                    db: Session = Depends(get_db)):
    """按 case_id 列表批量标记执行结果；仅更新传入的非空字段"""
    r = require_iteration(db, user, round_id)
    if not data.case_ids:
        raise HTTPException(status_code=400, detail="未选择用例")
    # 确保 case_ids 在当前迭代范围内（历史残留的人工增补记录不计入）
    selected = manual_case_ids(db, r)
    existing = {e.case_id: e for e in db.query(TestExecution).filter(TestExecution.round_id == r.id).all()}
    created = updated = skipped = 0
    today = datetime.now().date().isoformat()
    touched = []
    for cid in data.case_ids:
        if cid not in selected:
            case = db.query(TestCase).filter(TestCase.id == cid).first()
            if case:
                db.add(IterationCase(round_id=r.id, case_id=cid))
                selected.add(cid)
            else:
                skipped += 1; continue
        e = existing.get(cid)
        if not e:
            e = TestExecution(round_id=r.id, case_id=cid)
            db.add(e); created += 1
        else:
            updated += 1
        if data.result is not None:
            e.result = normalize_result(data.result)
        if data.executor is not None:
            e.executor = data.executor
        if data.exec_date is not None:
            e.exec_date = data.exec_date or today
        if data.bug_no is not None:
            e.bug_no = data.bug_no
        if data.remark is not None:
            e.remark = data.remark
        e.updated_at = datetime.now()
        touched.append(e)
    db.flush()
    for e in touched:
        sync_defect_from_execution(db, e)
    db.commit()
    return {"ok": True, "created": created, "updated": updated, "skipped": skipped}


class ReportGenIn(BaseModel):
    """报告模板中由用户手动填写的变量；统计与明细数据由系统自动汇总"""
    report_title: str = ""
    product_name: str = ""
    writer: str = ""
    reviewer: str = ""
    approver: str = ""
    env_desc: str = ""
    conclusion: str = ""
    risks: str = ""
    remark: str = ""


@router.put("/{round_id}/report/form")
def save_report_form(round_id: int, data: ReportGenIn,
                     user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    """保存测试报告模板变量草稿（参考转测单）：仅保存表单，不生成报告"""
    r = require_iteration(db, user, round_id, editable=True)
    d = db.query(ReportDraft).filter(ReportDraft.round_id == r.id).first()
    if not d:
        d = ReportDraft(round_id=r.id)
        db.add(d)
    for f in REPORT_FORM_FIELDS:
        setattr(d, f, (getattr(data, f) or "").strip())
    d.updated_by = user.id
    d.updated_at = datetime.now()
    db.commit()
    return {"ok": True}


REPORT_RESULT_LABELS = {"pass": "通过", "fail": "未通过", "blocked": "阻塞"}


def _esc(v) -> str:
    return html.escape(str(v if v is not None else ""))


def _esc_ml(v) -> str:
    return _esc(v).replace("\n", "<br/>")


# ---------- 第三方报告导入 ----------

class ReportConfirmIn(BaseModel):
    rows: list[dict]   # [{row_index, case_id, result, note}]


@router.post("/{round_id}/import/report")
def preview_import_report(round_id: int, file: UploadFile = File(...),
                          user: User = Depends(require_admin),
                          db: Session = Depends(get_db)):
    """上传第三方测试报告，解析 + 与系统用例做模糊匹配，返回预览表"""
    r = require_iteration(db, user, round_id)
    raw = file.file.read()
    fmt, parsed = rp.parse_report(file.filename or "", raw)
    if not parsed:
        raise HTTPException(status_code=400, detail=f"未能从文件中解析出用例（格式={fmt}）。支持：junitxml / pytest-json / robot / docx 表格 / excel 表格")
    # 只对当前迭代范围内的用例做匹配，避免匹配到其他任务的同名用例
    _, _, scope_ids = scope_requirement_ids(db, r)
    allowed_ids = (scope_case_ids(db, r, scope_ids)
                   | manual_case_ids(db, r, scope_ids))
    system_cases = (db.query(TestCase).filter(TestCase.id.in_(allowed_ids)).all()
                    if allowed_ids else [])
    matched = rp.match_cases(parsed, system_cases)
    # 统计
    hit = sum(1 for m in matched if m["match_id"] and m["match_score"] >= 50)
    auto_pass = sum(1 for m in matched if m["result"] == "pass")
    auto_fail = sum(1 for m in matched if m["result"] == "fail")
    auto_blocked = sum(1 for m in matched if m["result"] == "blocked")
    return {
        "format": fmt,
        "total": len(matched),
        "matched": hit,
        "unmatched": len(matched) - hit,
        "auto_pass": auto_pass,
        "auto_fail": auto_fail,
        "auto_blocked": auto_blocked,
        "rows": [{
            "row_index": i,
            "title": m["title"],
            "result": m["result"],
            "raw_result": m["raw_result"],
            "note": m["note"],
            "match_id": m["match_id"],
            "match_code": m["match_code"],
            "match_title": m["match_title"],
            "match_score": m["match_score"],
            "match_mode": m["match_mode"],
            "apply": bool(m["match_id"] and m["match_score"] >= 50),
        } for i, m in enumerate(matched)],
    }


@router.post("/{round_id}/import/report/confirm")
def confirm_import_report(round_id: int, data: ReportConfirmIn,
                          user: User = Depends(require_admin),
                          db: Session = Depends(get_db)):
    """前端从预览里勾选要导入的行 → 批量写入 TestExecution"""
    r = require_iteration(db, user, round_id)
    existing = {e.case_id: e for e in db.query(TestExecution)
                .filter(TestExecution.round_id == r.id).all()}
    created = updated = 0
    executor = user.display_name or user.username
    today = datetime.now().date().isoformat()
    for row in data.rows:
        cid = row.get("case_id")
        if not cid:
            continue
        e = existing.get(cid)
        if not e:
            e = TestExecution(round_id=r.id, case_id=cid)
            db.add(e); created += 1
        else:
            updated += 1
        e.result = normalize_result(row.get("result", "pass"))
        e.executor = executor
        e.exec_date = today
        if row.get("note"):
            e.remark = row["note"]
        e.updated_at = datetime.now()
    db.commit()
    return {"ok": True, "created": created, "updated": updated}


@router.post("/{round_id}/report/generate")
def generate_report(round_id: int, data: ReportGenIn,
                    user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    """按模板一键生成版本测试报告：自包含 HTML（可浏览器打印为 PDF 或用 Word 打开另存）。
    只读取数据、不要求修改权限，所有可见用户均可生成；
    测试结论的自动判定（依据执行结果智能分析）留待后续完善，当前由用户手动选择"""
    r = require_iteration(db, user, round_id)
    campaign = db.query(Campaign).filter(Campaign.id == r.campaign_id).first()
    order = db.query(TransferOrder).filter(TransferOrder.round_id == r.id).first()

    _, _, scope_ids = scope_requirement_ids(db, r)
    case_ids = scope_case_ids(db, r, scope_ids)
    case_map = ({c.id: c for c in db.query(TestCase)
                 .filter(TestCase.id.in_(case_ids), active_cases()).all()}
                if case_ids else {})
    execs = (db.query(TestExecution)
             .filter(TestExecution.round_id == r.id,
                     TestExecution.case_id.in_(case_ids))
             .order_by(TestExecution.case_id).all()) if case_ids else []

    total = len(execs)
    passed = sum(1 for e in execs if e.result == "pass")
    failed = sum(1 for e in execs if e.result == "fail")
    blocked = sum(1 for e in execs if e.result == "blocked")
    notrun = total - passed - failed - blocked
    pass_rate = round(passed / total * 100, 1) if total else 0.0
    # 缺陷清单以缺陷表为准：编号跟随最新缺陷记录（删除后重新登记会重新编号），
    # 并兼容仅通过执行记录关联的历史缺陷
    exec_ids = [e.id for e in execs]
    defect_filter = Defect.round_id == r.id
    if exec_ids:
        defect_filter = or_(defect_filter, Defect.exec_id.in_(exec_ids))
    defects = db.query(Defect).filter(defect_filter).order_by(Defect.id).all()

    title = data.report_title.strip() or f"{r.version_no or r.name} 版本测试报告"
    writer = data.writer.strip() or user.display_name
    period = f"{r.start_date or '—'} ~ {r.end_date or '—'}"

    def kv(label, value):
        return f"<tr><td>{_esc(label)}</td><td>{value}</td></tr>"

    # 测试范围：呈现转测单手动文本 + 下拉勾选条目（两者在表单中独立）
    scope_text = _order_scope_text(db, order, r.campaign_id)

    def order_text(field):
        return _esc_ml(scope_text.get(field, "")) or "无"

    exec_case_map = {e.id: e.case_id for e in execs}

    def defect_case_title(d):
        cid = d.case_id or exec_case_map.get(d.exec_id)
        return _esc(case_map[cid].title) if cid in case_map else ""

    defect_rows = "".join(
        f"<tr><td>BUG-{d.id:04d}</td><td>{_esc_ml(d.description)}</td>"
        f"<td>{_esc(d.status or '待修复')}</td>"
        f"<td>{defect_case_title(d)}</td></tr>"
        for d in defects) or '<tr><td colspan="4" style="text-align:center;color:#888">无</td></tr>'

    # 用例执行明细：与迭代页用例执行表口径一致（范围自动关联 + 有效手动增补，含未执行）
    manual_ids = manual_case_ids(db, r)
    all_case_ids = set(case_ids) | manual_ids
    detail_cases = (db.query(TestCase)
                    .filter(TestCase.id.in_(all_case_ids), active_cases())
                    .order_by(TestCase.id).all()) if all_case_ids else []
    exec_map = {e.case_id: e for e in db.query(TestExecution)
                .filter(TestExecution.round_id == r.id).all()}
    detail_rows = []
    for c in detail_cases:
        e = exec_map.get(c.id)
        label = REPORT_RESULT_LABELS.get(e.result, "未执行") if e else "未执行"
        cls = e.result if e and e.result in ("pass", "fail", "blocked") else ""
        detail_rows.append(
            f"<tr><td>{_esc(c.title)}</td>"
            f"<td>{_esc(c.priority or '—')}</td>"
            f"<td>{_esc(c.case_type or '—')}</td>"
            f"<td>{_esc(c.test_env or '—')}</td>"
            f"<td class='{cls}'>{label}</td>"
            f"<td>{_esc(e.executor) if e and e.executor else '—'}</td>"
            f"<td>{_esc(e.exec_date) if e and e.exec_date else '—'}</td></tr>")
    detail_rows = ("".join(detail_rows)
                   or '<tr><td colspan="7" style="text-align:center;color:#888">无</td></tr>')

    now = datetime.now()
    doc = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<title>{_esc(title)}</title>
<style>
body{{font-family:"Microsoft YaHei","SimSun",sans-serif;max-width:920px;margin:32px auto;padding:0 28px;color:#222;line-height:1.8;font-size:15px}}
h1{{text-align:center;font-size:26px;margin:0 0 6px;letter-spacing:1px}}
.sub{{text-align:center;color:#666;font-size:14px;margin-bottom:30px}}
h2{{font-size:19px;border-left:4px solid #1f5fbf;padding-left:10px;margin:32px 0 14px}}
table{{border-collapse:collapse;width:100%;font-size:14px;line-height:1.7;margin:10px 0}}
th,td{{border:1px solid #999;padding:8px 12px;text-align:left;vertical-align:middle}}
th{{background:#eef2f8;font-weight:600}}
.kv td:first-child{{background:#f7f8fa;font-weight:600;width:20%}}
.pass{{color:#1a7f37;font-weight:600}}.fail{{color:#c0392b;font-weight:600}}.blocked{{color:#b26a00;font-weight:600}}
.detail th,.detail td{{padding:6px 10px;font-size:13px;line-height:1.6}}
.sign{{display:flex;justify-content:space-between;margin-top:44px;width:100%}}
.sign div{{flex:1}}
.sign div:first-child{{text-align:left}}
.sign div:nth-child(2){{text-align:center}}
.sign div:last-child{{text-align:right}}
.foot{{margin-top:44px;color:#888;font-size:13px;text-align:center}}
</style></head><body>
<h1>{_esc(title)}</h1>
<p class="sub">报告日期：{now:%Y-%m-%d}</p>

<h2>一、基本信息</h2>
<table class="kv">
{kv('产品名称', _esc(data.product_name))}
{kv('所属任务', _esc(campaign.name if campaign else ''))}
{kv('硬件型号', _esc(order.hw_sn if order else ''))}
{kv('迭代版本', _esc(r.version_no or r.name))}
{kv('迭代周期', _esc(period))}
</table>

<h2>二、测试范围</h2>
<table class="kv">
{kv('新增设计', order_text('new_features'))}
{kv('回归缺陷', order_text('regression_defects'))}
{kv('基线功能', order_text('basic_features'))}
</table>

<h2>三、用例执行明细</h2>
<table class="detail"><tr><th>用例标题</th><th>优先级</th><th>用例类型</th><th>测试环境</th><th>测试结果</th><th>执行人</th><th>执行日期</th></tr>
{detail_rows}</table>

<h2>四、执行结果统计</h2>
<table><tr><th>执行总数</th><th>通过</th><th>未通过</th><th>阻塞</th><th>未执行</th><th>通过率</th></tr>
<tr><td>{total}</td><td class="pass">{passed}</td><td class="fail">{failed}</td><td class="blocked">{blocked}</td><td>{notrun}</td><td>{pass_rate}%</td></tr></table>

<h2>五、缺陷清单（{len(defects)} 项）</h2>
<table><tr><th style="width:10%">缺陷编号</th><th style="width:62%">缺陷描述</th><th style="width:8%">状态</th><th style="width:20%">关联用例</th></tr>
{defect_rows}</table>

<h2>六、测试结论</h2>
<table class="kv">
{kv('测试结论', _esc_ml(data.conclusion))}
{kv('风险与建议', _esc_ml(data.risks))}
{kv('备注', _esc_ml(data.remark))}
</table>

<div class="sign">
<div>编写人：{_esc(writer)}</div>
<div>审核人：{_esc(data.reviewer)}</div>
<div>批准人：{_esc(data.approver)}</div>
</div>

<p class="foot">本报告由版本测试系统按模板自动生成（{now:%Y-%m-%d %H:%M}），统计数据截至生成时刻</p>
</body></html>"""

    # 报告落盘并登记，迭代列表可链接到该版本最新一次生成的报告
    os.makedirs(REPORT_UPLOAD_DIR, exist_ok=True)
    stored = f"{r.id}_{now:%Y%m%d%H%M%S%f}.html"
    with open(os.path.join(REPORT_UPLOAD_DIR, stored), "w", encoding="utf-8") as f:
        f.write(doc)
    db.add(TestReport(round_id=r.id, title=title, url=stored,
                      uploaded_by=user.id, uploaded_at=now))
    db.commit()

    # 若任务已标记发布，则同步刷新发布产物中该迭代的报告副本
    try:
        from release_autopackage import refresh_round_report_artifact
        refresh_round_report_artifact(db, round_id=r.id, user_id=user.id)
    except Exception:
        db.rollback()

    filename = quote(f"{title}.html")
    return Response(
        content=doc.encode("utf-8"),
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


@router.post("/{round_id}/report/docx")
def generate_report_docx(round_id: int, data: ReportGenIn,
                         user: User = Depends(get_current_user),
                         db: Session = Depends(get_db)):
    """下载 Word 版测试报告：数据与 HTML 报告同源，可二次编辑"""
    r = require_iteration(db, user, round_id)
    order = db.query(TransferOrder).filter(TransferOrder.round_id == r.id).first()
    from report_docx import build_report_docx
    blob = build_report_docx(db, r, data, user,
                             _order_scope_text(db, order, r.campaign_id))
    title = data.report_title.strip() or f"{r.version_no or r.name} 版本测试报告"
    filename = quote(f"{title}.docx")
    return Response(
        content=blob,
        media_type=("application/vnd.openxmlformats-officedocument"
                    ".wordprocessingml.document"),
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


@router.get("/{round_id}/report/latest")
def latest_report(round_id: int, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """打开该迭代最新一次生成的测试报告；历史录入的外链报告直接跳转"""
    r = require_iteration(db, user, round_id)
    rep = (db.query(TestReport).filter(TestReport.round_id == r.id)
           .order_by(TestReport.uploaded_at.desc(), TestReport.id.desc()).first())
    if not rep:
        raise HTTPException(status_code=404, detail="该迭代尚未生成测试报告")
    url = (rep.url or "").strip()
    if url.startswith(("http://", "https://")):
        return RedirectResponse(url)
    path = os.path.join(REPORT_UPLOAD_DIR, os.path.basename(url))
    if not url or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="报告文件不存在，请重新生成")
    filename = quote(f"{rep.title or '测试报告'}.html")
    return FileResponse(
        path, media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f"inline; filename*=UTF-8''{filename}"},
    )


@router.delete("/{round_id}")
def delete_round(round_id: int, user: User = Depends(require_admin),
                 db: Session = Depends(get_db)):
    r = require_iteration(db, user, round_id)
    _delete_iteration_data(db, [r.id])
    db.commit()
    return {"ok": True}
