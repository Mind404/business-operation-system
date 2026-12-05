# 转测任务：任务信息、迭代版本、发布归档、任务级需求池与迭代覆盖
import io
import os
import re
import zipfile
from datetime import datetime
from typing import Optional
from urllib.parse import quote
from uuid import uuid4

from fastapi import (APIRouter, Depends, File, Form, HTTPException, UploadFile)
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from database import get_db
from models import (User, Campaign, Round, RequirementItem, IterationRequirement,
                    TestPoint, TestCase, IterationCase, TestExecution,
                    TransferOrder, TestReport, next_code, ReleaseArtifact,
                    CampaignReport)
from overall_report import REPORT_DIR as OVERALL_REPORT_DIR, generate_campaign_report
from release_note import (NOTE_DIR as RELEASE_NOTE_DIR, generate_release_note,
                          get_form as build_release_note_form,
                          release_note_title, render_release_note_docx)
from soft_delete import (active_requirements, active_points, active_cases,
                         soft_delete_requirement)
from security import get_current_user, require_admin
from services import (campaign_query, require_campaign, require_library,
                      campaign_summary, campaign_iterations, iteration_dict,
                      iteration_stats, new_feature_requirement_ids)

router = APIRouter(prefix="/api/campaigns", tags=["campaigns"])

# 需求优先级固定选项，不再默认「中」，创建/变更时必须显式选择
REQ_PRIORITIES = ("高", "中", "低")
# 需求类型 / 需求类别 / 体制类型 / 所属模块固定选项（非必填，非空值必须在选项内）
REQ_TYPES = ("功能", "性能")
REQ_SOURCES = ("新增设计", "回归缺陷", "基线功能")
REQ_SYSTEM_TYPES = ("移动通信", "物联网")
REQ_MODULES = ("协议栈", "物理层", "平台")


class CampaignIn(BaseModel):
    name: str
    description: str = ""
    target_version: str = ""
    plan_release_date: str = ""


class CampaignUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    target_version: Optional[str] = None
    plan_release_date: Optional[str] = None


class IterationIn(BaseModel):
    version_no: str = ""
    name: str = ""
    description: str = ""
    start_date: str = ""
    end_date: str = ""


class ReleaseIn(BaseModel):
    release: bool = True


class RequirementIn(BaseModel):
    title: str
    description: str = ""
    priority: str = ""
    req_type: str = ""
    source: str = ""
    system_type: str = ""
    module: str = ""
    developer: str = ""
    tester: str = ""
    acceptance: str = ""


class RequirementUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    priority: Optional[str] = None
    req_type: Optional[str] = None
    source: Optional[str] = None
    system_type: Optional[str] = None
    module: Optional[str] = None
    developer: Optional[str] = None
    tester: Optional[str] = None
    acceptance: Optional[str] = None


class CoverageIn(BaseModel):
    requirement_id: int
    round_id: int
    covered: bool = True


def _delete_iteration_data(db: Session, round_ids: list):
    if not round_ids:
        return
    db.query(TestExecution).filter(TestExecution.round_id.in_(round_ids)).delete(
        synchronize_session=False)
    db.query(IterationCase).filter(IterationCase.round_id.in_(round_ids)).delete(
        synchronize_session=False)
    db.query(TransferOrder).filter(TransferOrder.round_id.in_(round_ids)).delete(
        synchronize_session=False)
    db.query(TestReport).filter(TestReport.round_id.in_(round_ids)).delete(
        synchronize_session=False)
    db.query(IterationRequirement).filter(
        IterationRequirement.round_id.in_(round_ids)).delete(synchronize_session=False)
    db.query(Round).filter(Round.id.in_(round_ids)).delete(synchronize_session=False)


@router.get("")
def list_campaigns(user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    from defects import sync_execution_defects
    sync_execution_defects(db)
    return [campaign_summary(db, c, sync=False)
            for c in campaign_query(db, user).order_by(Campaign.id.desc()).all()]


@router.post("")
def create_campaign(data: CampaignIn, user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    if user.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色不能创建转测任务")
    if not data.name.strip():
        raise HTTPException(status_code=400, detail="任务名称不能为空")
    c = Campaign(name=data.name.strip(), description=data.description,
                 target_version=data.target_version.strip(),
                 plan_release_date=data.plan_release_date.strip(),
                 owner_id=user.id, created_by=user.id, status="active")
    db.add(c)
    db.commit()
    return {"id": c.id}


@router.get("/{campaign_id}")
def campaign_detail(campaign_id: int, user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id)
    info = campaign_summary(db, c)
    rounds = campaign_iterations(db, c.id)
    creator_map = {}
    for r in rounds:
        if r.created_by not in creator_map:
            u = db.query(User).filter(User.id == r.created_by).first()
            creator_map[r.created_by] = u.display_name if u else ""
    info["iterations"] = [iteration_dict(db, r, creator_map.get(r.created_by, ""))
                          for r in rounds]
    report = _latest_overall_report(db, c.id)
    info["overall_report"] = ({
        "id": report.id, "title": report.title,
        "generated_at": report.generated_at.isoformat() if report.generated_at else "",
    } if report else None)
    return info


@router.put("/{campaign_id}")
def update_campaign(campaign_id: int, data: CampaignUpdate,
                    user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id, editable=True)
    if data.name is not None:
        if not data.name.strip():
            raise HTTPException(status_code=400, detail="任务名称不能为空")
        c.name = data.name.strip()
    if data.description is not None:
        c.description = data.description
    if data.target_version is not None:
        c.target_version = data.target_version.strip()
    if data.plan_release_date is not None:
        c.plan_release_date = data.plan_release_date.strip()
    db.commit()
    return {"ok": True}


@router.delete("/{campaign_id}")
def delete_campaign(campaign_id: int, user: User = Depends(require_admin),
                    db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id)
    round_ids = [r.id for r in campaign_iterations(db, c.id)]
    _delete_iteration_data(db, round_ids)
    case_ids = [x[0] for x in db.query(TestCase.id)
                .filter(TestCase.campaign_id == c.id).all()]
    if case_ids:
        db.query(IterationCase).filter(IterationCase.case_id.in_(case_ids)).delete(
            synchronize_session=False)
        db.query(TestExecution).filter(TestExecution.case_id.in_(case_ids)).delete(
            synchronize_session=False)
    db.query(TestCase).filter(TestCase.campaign_id == c.id).delete(
        synchronize_session=False)
    db.query(TestPoint).filter(TestPoint.campaign_id == c.id).delete(
        synchronize_session=False)
    db.query(RequirementItem).filter(RequirementItem.campaign_id == c.id).delete(
        synchronize_session=False)
    db.delete(c)
    db.commit()
    return {"ok": True}


@router.post("/{campaign_id}/iterations")
def create_iteration(campaign_id: int, data: IterationIn,
                     user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id, editable=True)
    version_no = data.version_no.strip()
    if not version_no:
        raise HTTPException(status_code=400, detail="请填写迭代版本号")
    exists = db.query(Round).filter(Round.campaign_id == c.id,
                                    Round.version_no == version_no).first()
    if exists:
        raise HTTPException(status_code=400, detail="该版本号已存在于本任务")
    max_no = db.query(func.max(Round.iteration_no)).filter(
        Round.campaign_id == c.id).scalar() or 0
    r = Round(name=data.name.strip() or version_no,
              description=data.description, created_by=user.id,
              campaign_id=c.id, iteration_no=max_no + 1, version_no=version_no,
              start_date=data.start_date.strip(), end_date=data.end_date.strip())
    db.add(r)
    db.commit()
    return {"id": r.id}


@router.put("/{campaign_id}/iterations/{iteration_id}/release")
def mark_release(campaign_id: int, iteration_id: int, data: ReleaseIn,
                 user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    require_campaign(db, user, campaign_id, editable=True)
    r = db.query(Round).filter(Round.id == iteration_id,
                               Round.campaign_id == campaign_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="迭代不存在")
    if data.release:
        db.query(Round).filter(Round.campaign_id == campaign_id).update(
            {"is_release": False}, synchronize_session=False)
    r.is_release = data.release
    db.commit()
    report_id = None
    autopackage_info = {"report_ok": False, "round_reports": 0, "attachments": 0}
    if data.release:
        # 标记发布时自动生成一份覆盖多轮迭代的总体测试报告
        campaign = db.query(Campaign).filter(Campaign.id == campaign_id).first()
        overall = None
        try:
            overall = generate_campaign_report(db, campaign, user.id)
            report_id = overall.id
        except Exception:
            db.rollback()
        # 自动归档：总体报告 + 每迭代最新报告 + 执行附件总包
        try:
            from release_autopackage import autopackage_on_release
            arts = autopackage_on_release(
                db, campaign_id=campaign_id, release_round_id=iteration_id,
                overall_report=overall, user_id=user.id)
            # 统计一下给前端展示
            autopackage_info["report_ok"] = any(
                a.category == "测试报告" and "总体" in (a.file_name or "") for a in arts)
            autopackage_info["round_reports"] = sum(
                1 for a in arts if a.category == "测试报告" and "总体" not in (a.file_name or ""))
            autopackage_info["attachments"] = sum(
                1 for a in arts if a.category == "测试原始数据")
        except Exception:
            db.rollback()
    return {"ok": True, "overall_report_id": report_id, "autopackage": autopackage_info}


@router.post("/{campaign_id}/archive")
def archive_campaign(campaign_id: int, user: User = Depends(require_admin),
                     db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id)
    r = db.query(Round).filter(Round.campaign_id == c.id,
                               Round.is_release == True).first()  # noqa: E712
    if not r:
        raise HTTPException(status_code=400, detail="请先将一个迭代标记为发布版本")
    report_count = db.query(TestReport).filter(TestReport.round_id == r.id).count()
    if report_count == 0:
        raise HTTPException(status_code=400, detail="发布版本的转测报告尚未录入，暂不能归档")
    c.status = "archived"
    c.archived_at = datetime.now()
    db.commit()
    return {"ok": True}


# ---------------- 发布产物：版本包 / 测试报告 / 测试原始数据 ----------------

from storage_paths import UPLOAD_DIR

ARTIFACT_DIR = os.path.join(UPLOAD_DIR, "releases")
ARTIFACT_CATEGORIES = ("发布版本包", "测试报告", "测试原始数据", "发布说明")
# 用户手动可上传的产物类型；测试原始数据仍由系统在标记发布时自动归档
MANUAL_UPLOAD_CATEGORIES = ("发布版本包", "测试报告", "发布说明")
# 手动上传的扩展名限制：版本包必须为压缩包，测试报告/发布说明必须为 Word
MANUAL_UPLOAD_EXTENSIONS = {
    "发布版本包": (".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz"),
    "测试报告": (".docx",),
    "发布说明": (".docx",),
}
CATEGORY_LABELS = {"发布版本包": "发布版本（压缩包）", "测试报告": "测试报告",
                   "发布说明": "版本发布说明"}


def _latest_overall_report(db: Session, campaign_id: int):
    return (db.query(CampaignReport).filter(CampaignReport.campaign_id == campaign_id)
            .order_by(CampaignReport.id.desc()).first())


def _release_round(db: Session, campaign_id: int):
    return db.query(Round).filter(Round.campaign_id == campaign_id,
                                  Round.is_release == True).first()  # noqa: E712


def _artifact_dict(a: ReleaseArtifact) -> dict:
    return {
        "id": a.id, "category": a.category, "file_name": a.file_name,
        "size": a.size or 0,
        "uploaded_at": a.uploaded_at.isoformat() if a.uploaded_at else "",
    }


def _safe_file_name(name: str) -> str:
    base = os.path.basename(name or "file")
    return re.sub(r"[\\/:*?\"<>|]", "_", base).strip() or "file"


@router.get("/{campaign_id}/artifacts")
def list_artifacts(campaign_id: int, user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id)
    release = _release_round(db, c.id)
    items = (db.query(ReleaseArtifact)
             .filter(ReleaseArtifact.campaign_id == c.id)
             .order_by(ReleaseArtifact.id.desc()).all())
    report = _latest_overall_report(db, c.id)
    return {
        "release_version": (release.version_no or release.name) if release else "",
        "categories": list(ARTIFACT_CATEGORIES),
        "manual_categories": list(MANUAL_UPLOAD_CATEGORIES),
        "overall_report": ({
            "id": report.id, "title": report.title,
            "generated_at": report.generated_at.isoformat() if report.generated_at else "",
        } if report else None),
        "items": [_artifact_dict(a) for a in items],
    }


@router.post("/{campaign_id}/artifacts")
async def upload_artifact(campaign_id: int, category: str = Form(...),
                          file: UploadFile = File(...),
                          user: User = Depends(get_current_user),
                          db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id, editable=True)
    if c.status == "archived":
        raise HTTPException(status_code=400, detail="任务已归档，不能再上传发布产物")
    release = _release_round(db, c.id)
    if not release:
        raise HTTPException(status_code=400,
                            detail="请先将一个迭代标记为发布版本，再上传发布产物")
    if category not in MANUAL_UPLOAD_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail="测试原始数据在标记发布时自动归档，无需手动上传")
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="上传文件不能为空")
    os.makedirs(ARTIFACT_DIR, exist_ok=True)
    safe_name = _safe_file_name(file.filename)
    ext = os.path.splitext(safe_name)[1].lower()
    allowed = MANUAL_UPLOAD_EXTENSIONS[category]
    if ext not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"{CATEGORY_LABELS[category]}仅支持 {'/'.join(allowed)} 格式")
    stored_name = f"{c.id}_{datetime.now():%Y%m%d%H%M%S}_{uuid4().hex[:8]}{ext}"
    with open(os.path.join(ARTIFACT_DIR, stored_name), "wb") as f:
        f.write(content)
    # 同类型且同名的旧产物（如 .html 与 .docx）只保留最新上传的一份
    base_name = os.path.splitext(safe_name)[0].strip()
    for old in (db.query(ReleaseArtifact)
                .filter(ReleaseArtifact.campaign_id == c.id,
                        ReleaseArtifact.category == category).all()):
        if os.path.splitext(old.file_name or "")[0].strip() != base_name:
            continue
        old_path = os.path.join(ARTIFACT_DIR, old.stored_name)
        if os.path.exists(old_path):
            os.remove(old_path)
        db.delete(old)
    a = ReleaseArtifact(campaign_id=c.id, round_id=release.id,
                        category=category, file_name=safe_name,
                        stored_name=stored_name, size=len(content),
                        uploaded_by=user.id, uploaded_at=datetime.now())
    db.add(a)
    db.commit()
    return {"ok": True, "item": _artifact_dict(a)}


@router.get("/{campaign_id}/artifacts/{artifact_id}/download")
def download_artifact(campaign_id: int, artifact_id: int,
                      user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id)
    a = db.query(ReleaseArtifact).filter(
        ReleaseArtifact.id == artifact_id,
        ReleaseArtifact.campaign_id == c.id).first()
    if not a:
        raise HTTPException(status_code=404, detail="发布产物不存在")
    path = os.path.join(ARTIFACT_DIR, a.stored_name)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="文件已丢失，请重新上传")
    return FileResponse(path, filename=a.file_name,
                        headers={"Content-Disposition":
                                 f"attachment; filename*=UTF-8''{quote(a.file_name)}"})


@router.delete("/{campaign_id}/artifacts/{artifact_id}")
def delete_artifact(campaign_id: int, artifact_id: int,
                    user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id, editable=True)
    a = db.query(ReleaseArtifact).filter(
        ReleaseArtifact.id == artifact_id,
        ReleaseArtifact.campaign_id == c.id).first()
    if not a:
        raise HTTPException(status_code=404, detail="发布产物不存在")
    path = os.path.join(ARTIFACT_DIR, a.stored_name)
    if os.path.exists(path):
        os.remove(path)
    db.delete(a)
    db.commit()
    return {"ok": True}


@router.get("/{campaign_id}/artifacts/bundle")
def bundle_artifacts(campaign_id: int, user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    """一键打包：发布产物 + 最新总体测试报告 + 清单"""
    c = require_campaign(db, user, campaign_id)
    items = (db.query(ReleaseArtifact)
             .filter(ReleaseArtifact.campaign_id == c.id)
             .order_by(ReleaseArtifact.category, ReleaseArtifact.id).all())
    if not items:
        raise HTTPException(status_code=400, detail="暂无可打包的发布产物")
    report = _latest_overall_report(db, c.id)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for a in items:
            path = os.path.join(ARTIFACT_DIR, a.stored_name)
            if os.path.exists(path):
                zf.write(path, f"{a.category}/{a.file_name}")
        if report:
            rpath = os.path.join(OVERALL_REPORT_DIR, report.file_name)
            if os.path.exists(rpath):
                zf.write(rpath, f"总体测试报告/{report.file_name}")
        manifest = [f"转测任务：{c.name}", f"目标版本：{c.target_version}",
                    f"打包时间：{datetime.now():%Y-%m-%d %H:%M:%S}", "", "包含文件："]
        manifest += [f"- [{a.category}] {a.file_name}" for a in items]
        if report:
            manifest.append(f"- [总体测试报告] {report.file_name}")
        zf.writestr("清单.txt", "\n".join(manifest))
    zip_name = f"{c.name}_发布产物_{datetime.now():%Y%m%d}.zip"
    buf.seek(0)
    return Response(content=buf.read(), media_type="application/zip",
                    headers={"Content-Disposition":
                             f"attachment; filename*=UTF-8''{quote(zip_name)}"})


@router.get("/{campaign_id}/report/overall")
def get_overall_report(campaign_id: int, download: int = 0,
                       user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id)
    report = _latest_overall_report(db, c.id)
    if not report:
        raise HTTPException(status_code=404, detail="暂无总体测试报告")
    path = os.path.join(OVERALL_REPORT_DIR, report.file_name)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="总体测试报告文件已丢失")
    disposition = "attachment" if download else "inline"
    return FileResponse(path, media_type="text/html",
                        headers={"Content-Disposition":
                                 f"{disposition}; filename*=UTF-8''{quote(report.title)}.html",
                                 "Cache-Control": "no-store"})


@router.post("/{campaign_id}/report/overall/generate")
def regenerate_overall_report(campaign_id: int,
                              user: User = Depends(get_current_user),
                              db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id, editable=True)
    report = generate_campaign_report(db, c, user.id)
    # 发布产物中的总体报告是标记发布时的快照副本，重新生成后需同步刷新
    try:
        from release_autopackage import refresh_overall_artifact
        refresh_overall_artifact(db, campaign_id=c.id,
                                 overall_report=report, user_id=user.id)
    except Exception:
        db.rollback()
    src = os.path.join(OVERALL_REPORT_DIR, report.file_name)
    if not os.path.exists(src):
        raise HTTPException(status_code=500, detail="报告生成后文件丢失")
    return FileResponse(src, media_type="text/html",
                        headers={"Content-Disposition":
                                 f"attachment; filename*=UTF-8''{quote(report.title)}.html",
                                 "Cache-Control": "no-store"})


class ReleaseNoteIn(BaseModel):
    """版本发布说明中由用户填写的部分（自动生成部分不接收）"""
    version_type: str = ""
    release_scope: str = ""
    overview: str = ""
    incompatibles: str = ""
    upgrade_notes: str = ""
    support_info: str = ""


@router.get("/{campaign_id}/release-note/form")
def get_release_note_form(campaign_id: int,
                          user: User = Depends(get_current_user),
                          db: Session = Depends(get_db)):
    """版本发布说明弹窗：返回自动生成内容 + 上次保存的草稿"""
    c = require_campaign(db, user, campaign_id)
    # 显式声明 UTF-8，避免部分客户端按 Latin-1 解码中文导致乱码
    return JSONResponse(build_release_note_form(db, c),
                        headers={"Content-Type":
                                 "application/json; charset=utf-8"})


@router.post("/{campaign_id}/release-note")
def create_release_note(campaign_id: int, payload: ReleaseNoteIn,
                        user: User = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    """保存草稿并生成版本发布说明，同步刷新发布产物副本后返回文件下载"""
    c = require_campaign(db, user, campaign_id, editable=True)
    note = generate_release_note(db, c, user.id, payload.model_dump())
    try:
        from release_autopackage import refresh_release_note_artifact
        refresh_release_note_artifact(db, campaign_id=c.id,
                                      note=note, user_id=user.id)
    except Exception:
        db.rollback()
    src = os.path.join(RELEASE_NOTE_DIR, note.file_name)
    if not os.path.exists(src):
        raise HTTPException(status_code=500, detail="版本发布说明生成后文件丢失")
    return FileResponse(src, media_type="text/html",
                        headers={"Content-Disposition":
                                 f"attachment; filename*=UTF-8''{quote(note.title)}.html",
                                 "Cache-Control": "no-store"})


@router.post("/{campaign_id}/release-note/docx")
def create_release_note_docx(campaign_id: int, payload: ReleaseNoteIn,
                             user: User = Depends(get_current_user),
                             db: Session = Depends(get_db)):
    """保存草稿并导出可直接二次编辑的 Word 版本（不改变现有 HTML 归档链路）"""
    c = require_campaign(db, user, campaign_id, editable=True)
    content = render_release_note_docx(db, c, user.id, payload.model_dump())
    version_no = quote(release_note_title(db, c))
    return Response(content=content, media_type=(
                        "application/vnd.openxmlformats-officedocument"
                        ".wordprocessingml.document"),
                    headers={"Content-Disposition":
                             f"attachment; filename*=UTF-8''{version_no}.docx",
                             "Cache-Control": "no-store"})


# ---------------- 任务级需求池与迭代覆盖 ----------------

@router.get("/{campaign_id}/requirements")
def list_requirements(campaign_id: int, user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    c = require_campaign(db, user, campaign_id)
    items = (db.query(RequirementItem)
             .filter(RequirementItem.campaign_id == c.id, active_requirements())
             .order_by(RequirementItem.id).all())
    rounds = campaign_iterations(db, c.id)
    ids = [i.id for i in items]
    links = (db.query(IterationRequirement)
             .filter(IterationRequirement.requirement_id.in_(ids)).all() if ids else [])
    cover_map = {}
    for l in links:
        cover_map.setdefault(l.requirement_id, {})[l.round_id] = bool(l.covered)
    # 覆盖状态由「测试范围」决定：转测单新增设计选中的需求在本迭代自动覆盖（只读）
    for it in rounds:
        for rid in new_feature_requirement_ids(db, it.id):
            if rid in set(ids):
                cover_map.setdefault(rid, {})[it.id] = True

    point_counts = dict(db.query(TestPoint.requirement_id, func.count())
                        .filter(TestPoint.campaign_id == c.id, active_points())
                        .group_by(TestPoint.requirement_id).all())
    case_counts = dict(
        db.query(TestPoint.requirement_id, func.count(TestCase.id))
        .join(TestCase, TestCase.test_point_id == TestPoint.id)
        .filter(TestPoint.campaign_id == c.id, active_points(),
                TestCase.deleted_at.is_(None))
        .group_by(TestPoint.requirement_id).all())

    return {
        "iterations": [{"id": r.id, "version_no": r.version_no or r.name,
                        "iteration_no": r.iteration_no, "is_release": bool(r.is_release)}
                       for r in rounds],
        "items": [{
            "id": i.id, "code": i.code, "title": i.title,
            "description": i.description, "priority": i.priority,
            "req_type": i.req_type, "req_source": i.source,
            "system_type": i.system_type or "", "module": i.module,
            "developer": i.developer,
            "tester": i.tester, "acceptance": i.acceptance,
            "test_point_count": point_counts.get(i.id, 0),
            "case_count": case_counts.get(i.id, 0),
            "coverage": cover_map.get(i.id, {}),
        } for i in items],
    }


@router.post("/{campaign_id}/requirements")
def create_requirement(campaign_id: int, data: RequirementIn,
                       user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    require_library(db, user, campaign_id)
    title = data.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="需求标题不能为空")
    priority = data.priority.strip()
    if not priority:
        raise HTTPException(status_code=400, detail="请选择需求优先级（高/中/低）")
    if priority not in REQ_PRIORITIES:
        raise HTTPException(status_code=400, detail="需求优先级必须为：高 / 中 / 低")
    req_type = data.req_type.strip()
    if not req_type:
        raise HTTPException(status_code=400, detail="请选择需求类型（功能 / 性能）")
    if req_type not in REQ_TYPES:
        raise HTTPException(status_code=400, detail="需求类型必须为：功能 / 性能")
    source = data.source.strip()
    if not source:
        raise HTTPException(status_code=400,
                            detail="请选择需求类别（新增设计 / 回归缺陷 / 基线功能）")
    if source not in REQ_SOURCES:
        raise HTTPException(status_code=400,
                            detail="需求类别必须为：新增设计 / 回归缺陷 / 基线功能")
    # v16 对接调整：体制类型 / 所属模块 允许外部系统传入自由文本（非空即可），
    # 前端下拉选项不变；旧的固定枚举校验只保留给本系统页面使用时的提示。
    system_type = data.system_type.strip()
    if not system_type:
        raise HTTPException(status_code=400, detail="体制类型不能为空")
    module = data.module.strip()
    if not module:
        raise HTTPException(status_code=400, detail="所属模块不能为空")
    # 需求编号由系统自动生成（全库递增），忽略请求中的人工编号
    code = next_code(db, RequirementItem, campaign_id, "REQ")
    item = RequirementItem(campaign_id=0, code=code, title=title,
                           description=data.description, priority=priority,
                           req_type=req_type, source=source,
                           system_type=system_type, module=module,
                           developer=data.developer, tester=data.tester,
                           acceptance=data.acceptance)
    db.add(item)
    db.commit()
    return {"id": item.id}


@router.put("/{campaign_id}/requirements/coverage")
def update_coverage(campaign_id: int, data: CoverageIn,
                    user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    # 覆盖状态改为系统自动推导，禁止手工写入
    raise HTTPException(status_code=400,
                        detail="覆盖状态由版本转测的「测试范围」自动决定，请通过转测单或测试范围维护")


@router.put("/{campaign_id}/requirements/{requirement_id}")
def update_requirement(campaign_id: int, requirement_id: int,
                       data: RequirementUpdate,
                       user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    require_library(db, user, campaign_id)
    item = db.query(RequirementItem).filter(
        RequirementItem.id == requirement_id, active_requirements()).first()
    if not item:
        raise HTTPException(status_code=404, detail="需求不存在")
    # 需求编号为系统生成，创建后不可修改
    # 优先级仅在发生变更时校验（与测试方法同策略：旧值未动可保存其他字段）
    if (data.priority is not None and data.priority.strip() != item.priority
            and data.priority.strip() not in REQ_PRIORITIES):
        raise HTTPException(status_code=400, detail="请选择需求优先级（高/中/低）")
    # 需求类型 / 所属模块：仅在发生变更时校验（旧值未动可保存其他字段）
    if (data.req_type is not None and data.req_type.strip() != item.req_type
            and data.req_type.strip() and data.req_type.strip() not in REQ_TYPES):
        raise HTTPException(status_code=400, detail="需求类型必须为：功能 / 性能")
    if (data.source is not None and data.source.strip() != item.source
            and data.source.strip() and data.source.strip() not in REQ_SOURCES):
        raise HTTPException(status_code=400,
                            detail="需求类别必须为：新增设计 / 回归缺陷 / 基线功能")
    # v16 对接调整：这两个字段允许自由文本，修改时只要求非空
    if (data.system_type is not None and data.system_type.strip() != (item.system_type or "")
            and not data.system_type.strip()):
        raise HTTPException(status_code=400, detail="体制类型不能为空")
    if (data.module is not None and data.module.strip() != item.module
            and not data.module.strip()):
        raise HTTPException(status_code=400, detail="所属模块不能为空")
    for field in ("title", "description", "priority", "req_type", "source", "system_type",
                  "module", "developer", "tester", "acceptance"):
        value = getattr(data, field)
        if value is not None:
            setattr(item, field, value.strip()
                    if field in ("title", "priority", "req_type", "source", "system_type",
                                 "module", "developer", "tester")
                    else value)
    if not item.title.strip():
        raise HTTPException(status_code=400, detail="需求标题不能为空")
    item.updated_at = datetime.now()
    db.commit()
    return {"ok": True}


@router.delete("/{campaign_id}/requirements/{requirement_id}")
def delete_requirement(campaign_id: int, requirement_id: int,
                       user: User = Depends(require_admin),
                       db: Session = Depends(get_db)):
    item = db.query(RequirementItem).filter(
        RequirementItem.id == requirement_id, active_requirements()).first()
    if not item:
        raise HTTPException(status_code=404, detail="需求不存在")
    result = soft_delete_requirement(db, item, user.id)
    db.commit()
    return {"ok": True, "recycled": result}


class IdsIn(BaseModel):
    ids: list[int] = []


@router.post("/{campaign_id}/requirements/batch-delete")
def batch_delete_requirements(campaign_id: int, data: IdsIn,
                              user: User = Depends(require_admin),
                              db: Session = Depends(get_db)):
    """批量删除需求（仅管理员）：连同测试点、用例整棵子树进入回收站"""
    require_admin(user)
    deleted = 0
    for rid in data.ids:
        try:
            delete_requirement(campaign_id, rid, user, db)
            deleted += 1
        except HTTPException:
            continue
    return {"ok": True, "deleted": deleted}


@router.post("/{campaign_id}/requirements/batch-copy")
def batch_copy_requirements(campaign_id: int, data: IdsIn,
                            user: User = Depends(require_admin),
                            db: Session = Depends(get_db)):
    """批量复制需求：连同其测试点与用例整棵子树复制，编号由系统自动生成（仅管理员）"""
    req_n = point_n = case_n = 0
    for rid in data.ids:
        src = db.query(RequirementItem).filter(
            RequirementItem.id == rid, active_requirements()).first()
        if not src:
            continue
        req = RequirementItem(campaign_id=0,
                              code=next_code(db, RequirementItem, campaign_id, "REQ"),
                              title=(src.title or "") + "（副本）",
                              description=src.description, priority=src.priority,
                              req_type=src.req_type, source=src.source,
                              system_type=src.system_type, module=src.module,
                              developer=src.developer, tester=src.tester,
                              acceptance=src.acceptance)
        db.add(req)
        db.flush()
        req_n += 1
        for p in db.query(TestPoint).filter(
                TestPoint.requirement_id == src.id,
                TestPoint.deleted_at.is_(None)).all():
            pt = TestPoint(campaign_id=0,
                           code=next_code(db, TestPoint, campaign_id, "TP"),
                           requirement_id=req.id, title=p.title,
                           design_method=p.design_method, expected=p.expected)
            db.add(pt)
            db.flush()
            point_n += 1
            for x in db.query(TestCase).filter(
                    TestCase.test_point_id == p.id,
                    TestCase.deleted_at.is_(None)).all():
                db.add(TestCase(campaign_id=0,
                                code=next_code(db, TestCase, campaign_id, "TC"),
                                test_point_id=pt.id, title=x.title,
                                priority=x.priority, case_type=x.case_type,
                                test_env=x.test_env, module=x.module,
                                precondition=x.precondition, steps=x.steps,
                                expected=x.expected))
                db.flush()
                case_n += 1
    db.commit()
    return {"ok": True, "requirements": req_n, "points": point_n, "cases": case_n}


class RequirementBatchUpdateIn(BaseModel):
    ids: list[int] = []
    fields: dict = {}


@router.post("/{campaign_id}/requirements/batch-update")
def batch_update_requirements(campaign_id: int, data: RequirementBatchUpdateIn,
                              user: User = Depends(get_current_user),
                              db: Session = Depends(get_db)):
    """批量修改需求：仅应用 fields 中给出的字段，未给出的保持不变（标题不允许批量修改）"""
    allowed = {"description", "priority", "req_type", "source", "system_type",
               "module", "developer", "tester", "acceptance"}
    unknown = sorted(set(data.fields) - allowed)
    if unknown:
        raise HTTPException(status_code=400,
                            detail="不支持的字段：" + "、".join(unknown))
    if not data.ids:
        raise HTTPException(status_code=400, detail="未选择需求")
    if not data.fields:
        raise HTTPException(status_code=400, detail="未选择要修改的字段")
    updated, errors = 0, []
    for rid in data.ids:
        try:
            update_requirement(campaign_id, rid,
                               RequirementUpdate(**data.fields), user, db)
            updated += 1
        except HTTPException as e:
            errors.append(f"需求#{rid}：{e.detail}")
    return {"ok": True, "updated": updated, "errors": errors}

