# 标记发布后自动归档：总体报告 + 每迭代最新报告 + 执行附件总包
# 所有自动产物都打上 category，便于一键打包与归档校验
import io
import os
import shutil
import zipfile
from datetime import datetime

from models import (Campaign, CampaignReport, Defect, ExecutionAttachment,
                    ReleaseArtifact, ReleaseNote, Round, TestCase,
                    TestExecution, TestReport)


# 各目录和常量在被引用模块里已有定义，这里直接通过 campaigns.py 引用
def _ensure_dir(path: str):
    os.makedirs(path, exist_ok=True)


def _copy_to_artifact(db, *, campaign_id: int, round_id, category: str,
                      source_path: str, file_name: str, user_id: int) -> ReleaseArtifact | None:
    """把外部已有文件复制进 ARTIFACT_DIR，登记 ReleaseArtifact；已存在则更新时间/大小"""
    from routers.campaigns import ARTIFACT_DIR
    if not source_path or not os.path.exists(source_path):
        return None
    _ensure_dir(ARTIFACT_DIR)
    size = os.path.getsize(source_path)
    ext = os.path.splitext(file_name)[1]
    stored_name = f"auto_{category}_{campaign_id}_{datetime.now():%Y%m%d%H%M%S%f}_{os.getpid()}{ext}"
    target = os.path.join(ARTIFACT_DIR, stored_name)
    shutil.copy2(source_path, target)
    a = ReleaseArtifact(
        campaign_id=campaign_id, round_id=round_id,
        category=category, file_name=file_name,
        stored_name=stored_name, size=size,
        uploaded_by=user_id, uploaded_at=datetime.now(),
    )
    db.add(a)
    db.commit()
    return a


def _cleanup_auto_artifacts(db, campaign_id: int, categories: list[str]):
    """重新标记发布时，自动归档的报告/原始数据应先清旧，避免重复积累。
    发布版本包永远是用户手动上传，不在此列表里。"""
    items = (db.query(ReleaseArtifact)
             .filter(ReleaseArtifact.campaign_id == campaign_id,
                     ReleaseArtifact.category.in_(categories)).all())
    for a in items:
        from routers.campaigns import ARTIFACT_DIR
        try:
            path = os.path.join(ARTIFACT_DIR, a.stored_name)
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
        db.delete(a)
    db.commit()


def _gather_execution_attachments(db, campaign_id: int, upload_dir: str):
    """把该任务下全部迭代执行记录中用户上传的附件收集出来，
    返回 list[(round_obj, original_name, stored_path)]；
    优先读多附件表 execution_attachments，其次兜底读 TestExecution.attachment_path。"""
    rounds = db.query(Round).filter(Round.campaign_id == campaign_id).all()
    result = []
    round_ids = [r.id for r in rounds]
    round_map = {r.id: r for r in rounds}

    # 多附件表
    exec_map = {e.id: (e.round_id, e.case_id)
                for e in db.query(TestExecution)
                .filter(TestExecution.round_id.in_(round_ids)).all()}
    atts = (db.query(ExecutionAttachment)
            .filter(ExecutionAttachment.exec_id.in_(exec_map.keys()))
            .order_by(ExecutionAttachment.id).all())
    seen_exec_ids = set()
    for a in atts:
        r_id, c_id = exec_map.get(a.exec_id, (None, None))
        if r_id is None:
            continue
        path = os.path.join(upload_dir, a.stored_name)
        if not os.path.exists(path):
            continue
        case_title = (db.query(TestCase.title).filter(TestCase.id == c_id).scalar()
                      or "用例")
        result.append((round_map[r_id], a.file_name or os.path.basename(a.stored_name), path, case_title))
        seen_exec_ids.add(a.exec_id)

    # 历史单附件兜底：没有进 execution_attachments 表的
    legacy = (db.query(TestExecution).filter(
        TestExecution.round_id.in_(round_ids),
        TestExecution.attachment_path.isnot(None),
        TestExecution.attachment_path != "").all())
    for e in legacy:
        if e.id in seen_exec_ids:
            continue
        path = os.path.join(upload_dir, e.attachment_path)
        if not os.path.exists(path):
            continue
        case_title = (db.query(TestCase.title).filter(TestCase.id == e.case_id).scalar()
                      or "用例")
        result.append((round_map[e.round_id],
                       e.attachment_name or os.path.basename(e.attachment_path),
                       path, case_title))
    return result


def refresh_overall_artifact(db, *, campaign_id: int,
                             overall_report: CampaignReport, user_id: int):
    """重新生成总体报告后，同步刷新发布产物中自动归档的总体报告副本，
    避免产物列表继续下载到历史版本。"""
    from routers.campaigns import ARTIFACT_DIR
    from overall_report import REPORT_DIR as OVERALL_REPORT_DIR
    if not overall_report:
        return None
    release = (db.query(Round)
               .filter(Round.campaign_id == campaign_id,
                       Round.is_release == True).first())  # noqa: E712
    if not release:
        return None
    src = os.path.join(OVERALL_REPORT_DIR, overall_report.file_name)
    if not os.path.exists(src):
        return None
    olds = (db.query(ReleaseArtifact)
            .filter(ReleaseArtifact.campaign_id == campaign_id,
                    ReleaseArtifact.category == "测试报告").all())
    for a in olds:
        if "总体" not in (a.file_name or ""):
            continue
        path = os.path.join(ARTIFACT_DIR, a.stored_name)
        shared = (db.query(ReleaseArtifact)
                  .filter(ReleaseArtifact.stored_name == a.stored_name,
                          ReleaseArtifact.id != a.id).count())
        # 历史数据可能存在多条产物共用同一物理文件，仍有引用时不能删除
        if shared == 0 and os.path.exists(path):
            os.remove(path)
        db.delete(a)
    db.commit()
    return _copy_to_artifact(
        db, campaign_id=campaign_id, round_id=release.id,
        category="测试报告", source_path=src,
        file_name=f"{overall_report.title}.html", user_id=user_id)


def refresh_round_report_artifact(db, *, round_id: int, user_id: int):
    """重新生成某迭代的测试报告后，同步刷新发布产物中该迭代的归档副本。"""
    from routers.campaigns import ARTIFACT_DIR
    from routers.rounds import REPORT_UPLOAD_DIR
    r = db.query(Round).filter(Round.id == round_id).first()
    if not r:
        return None
    campaign_id = r.campaign_id
    # 只在有发布版本的任务里刷新（否则没有发布产物）
    release = (db.query(Round)
               .filter(Round.campaign_id == campaign_id,
                       Round.is_release == True).first())  # noqa: E712
    if not release:
        return None
    latest = (db.query(TestReport).filter(TestReport.round_id == r.id)
              .order_by(TestReport.uploaded_at.desc(), TestReport.id.desc()).first())
    if not latest:
        return None
    url = (latest.url or "").strip()
    if url.startswith(("http://", "https://")) or not url:
        return None
    src = os.path.join(REPORT_UPLOAD_DIR, os.path.basename(url))
    if not os.path.exists(src):
        return None

    # 删除旧归档中属于该迭代的测试报告副本（排除总体报告）
    olds = (db.query(ReleaseArtifact)
            .filter(ReleaseArtifact.campaign_id == campaign_id,
                    ReleaseArtifact.category == "测试报告",
                    ReleaseArtifact.round_id == r.id).all())
    for a in olds:
        path = os.path.join(ARTIFACT_DIR, a.stored_name)
        shared = (db.query(ReleaseArtifact)
                  .filter(ReleaseArtifact.stored_name == a.stored_name,
                          ReleaseArtifact.id != a.id).count())
        if shared == 0 and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
        db.delete(a)
    db.commit()

    title = (latest.title or "").strip() or f"{r.version_no or r.name} 测试报告"
    ext = os.path.splitext(src)[1] or ".html"
    return _copy_to_artifact(
        db, campaign_id=campaign_id, round_id=r.id,
        category="测试报告", source_path=src,
        file_name=f"{title}{ext}", user_id=user_id,
    )


def refresh_release_note_artifact(db, *, campaign_id: int,
                                  note: ReleaseNote, user_id: int):
    """生成版本发布说明后，同步刷新发布产物中的副本（同一任务只保留最新一份）。"""
    from routers.campaigns import ARTIFACT_DIR
    from release_note import NOTE_DIR
    if not note:
        return None
    release = (db.query(Round)
               .filter(Round.campaign_id == campaign_id,
                       Round.is_release == True).first())  # noqa: E712
    if not release:
        return None
    src = os.path.join(NOTE_DIR, note.file_name)
    if not os.path.exists(src):
        return None
    olds = (db.query(ReleaseArtifact)
            .filter(ReleaseArtifact.campaign_id == campaign_id,
                    ReleaseArtifact.category == "发布说明").all())
    for a in olds:
        path = os.path.join(ARTIFACT_DIR, a.stored_name)
        shared = (db.query(ReleaseArtifact)
                  .filter(ReleaseArtifact.stored_name == a.stored_name,
                          ReleaseArtifact.id != a.id).count())
        if shared == 0 and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
        db.delete(a)
    db.commit()
    return _copy_to_artifact(
        db, campaign_id=campaign_id, round_id=release.id,
        category="发布说明", source_path=src,
        file_name=f"{note.title}.html", user_id=user_id)


def autopackage_on_release(db, *, campaign_id: int, release_round_id: int,
                           overall_report: CampaignReport, user_id: int) -> list[ReleaseArtifact]:
    """标记发布时自动生成四类产物：
    1. 总体测试报告（来自 CampaignReport）
    2. 版本发布说明（来自 ReleaseNote，若已生成）
    3. 每个迭代版本的最新测试报告（来自 TestReport）
    4. 所有迭代执行记录的原始附件总包（zip）
    返回新登记的 ReleaseArtifact 列表。"""
    from routers.rounds import REPORT_UPLOAD_DIR, EXEC_UPLOAD_DIR
    from routers.campaigns import ARTIFACT_DIR
    from overall_report import REPORT_DIR as OVERALL_REPORT_DIR

    auto_categories = ["测试报告", "测试原始数据", "发布说明"]
    _cleanup_auto_artifacts(db, campaign_id, auto_categories)

    artifacts: list[ReleaseArtifact] = []
    _ensure_dir(ARTIFACT_DIR)

    # 1) 总体测试报告
    if overall_report:
        src = os.path.join(OVERALL_REPORT_DIR, overall_report.file_name)
        if os.path.exists(src):
            a = _copy_to_artifact(
                db, campaign_id=campaign_id, round_id=release_round_id,
                category="测试报告", source_path=src,
                file_name=f"{overall_report.title}.html", user_id=user_id,
            )
            if a: artifacts.append(a)

    # 2) 版本发布说明：已生成过则归档最新一份
    note = (db.query(ReleaseNote)
            .filter(ReleaseNote.campaign_id == campaign_id)
            .order_by(ReleaseNote.id.desc()).first())
    if note:
        from release_note import NOTE_DIR
        src = os.path.join(NOTE_DIR, note.file_name)
        if os.path.exists(src):
            a = _copy_to_artifact(
                db, campaign_id=campaign_id, round_id=release_round_id,
                category="发布说明", source_path=src,
                file_name=f"{note.title}.html", user_id=user_id,
            )
            if a: artifacts.append(a)

    # 3) 每个迭代最新一次生成的测试报告
    rounds = db.query(Round).filter(Round.campaign_id == campaign_id).all()
    for r in rounds:
        rep = (db.query(TestReport).filter(TestReport.round_id == r.id)
               .order_by(TestReport.uploaded_at.desc(), TestReport.id.desc()).first())
        if not rep:
            continue
        url = (rep.url or "").strip()
        if url.startswith(("http://", "https://")) or not url:
            # 外链报告不做本地复制
            continue
        src = os.path.join(REPORT_UPLOAD_DIR, os.path.basename(url))
        if not os.path.exists(src):
            continue
        title = (rep.title or "").strip() or f"{r.version_no or r.name} 测试报告"
        # 标题里通常已含版本号/迭代名，不再重复加前缀
        ext = os.path.splitext(src)[1] or ".html"
        a = _copy_to_artifact(
            db, campaign_id=campaign_id, round_id=r.id,
            category="测试报告", source_path=src,
            file_name=f"{title}{ext}", user_id=user_id,
        )
        if a: artifacts.append(a)

    # 4) 所有执行记录的原始附件打成总包
    attachments = _gather_execution_attachments(db, campaign_id, EXEC_UPLOAD_DIR)
    if attachments:
        buf = io.BytesIO()
        round_name_map = {r.id: r.version_no or r.name for r in rounds}
        seen = {}
        def safe_name(name: str) -> str:
            bad = '\\/:*?"<>|'
            return "".join("_" if c in bad else c for c in name).strip() or "file"
        # 清单内容要先准备好再开 zip 上下文
        overall = db.query(Campaign).filter(Campaign.id == campaign_id).first()
        manifest = [
            f"转测任务：{overall.name if overall else campaign_id}",
            f"发布版本：{round_name_map.get(release_round_id, '')}",
            f"打包时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
            f"附件总数：{len(attachments)} 个",
            "",
            "附件清单（按迭代分目录）：",
        ]
        seen_paths = set()
        for r, orig, src, _case_title in attachments:
            folder = round_name_map.get(r.id, str(r.id))
            key = (folder, orig)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            manifest.append(f"  - [{folder}] {orig}")
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for r, orig, src, _case_title in attachments:
                folder = round_name_map.get(r.id, str(r.id))
                base = safe_name(orig)
                key = (folder, base)
                count = seen.get(key, 0) + 1
                seen[key] = count
                entry = f"{folder}/{('dup_' + str(count) + '_') if count > 1 else ''}{base}"
                zf.write(src, entry)
            zf.writestr("清单.txt", "\n".join(manifest))
        buf.seek(0)
        ts = datetime.now()
        stored = f"auto_原始数据_{campaign_id}_{ts:%Y%m%d%H%M%S}.zip"
        target = os.path.join(ARTIFACT_DIR, stored)
        with open(target, "wb") as f:
            f.write(buf.read())
        size = os.path.getsize(target)
        a = ReleaseArtifact(
            campaign_id=campaign_id, round_id=release_round_id,
            category="测试原始数据",
            file_name=f"执行记录原始附件_{round_name_map.get(release_round_id, '')}.zip",
            stored_name=stored, size=size,
            uploaded_by=user_id, uploaded_at=ts,
        )
        db.add(a)
        db.commit()
        artifacts.append(a)

    return artifacts
