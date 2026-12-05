# -*- coding: utf-8 -*-
"""当前原生部门测试（qt_*）与经典版旧库之间的显式双库同步。

原则：
  - 不做实时双写，避免两套模型互相污染；只在外壳页由平台管理员手动触发。
  - 同步前停经典版子进程，同步后自动拉起，保证 SQLite 读写一致。
  - 保留原 ID，附件按存储名复制；经典版用户表不参与覆盖。
"""
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from . import launcher

BASE_DIR = Path(__file__).resolve().parent
APP_DIR = BASE_DIR.parents[1]
CURRENT_DB = APP_DIR / "data" / "quality_testing.db"
CURRENT_UPLOADS = APP_DIR / "data" / "quality_testing_uploads"
CLASSIC_BACKEND = BASE_DIR / "classic" / "backend"
CLASSIC_UPLOADS = launcher.UPLOAD_DIR


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _connect(path):
    con = sqlite3.connect(str(path), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=15000")
    return con


def _cols(con, table):
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}


def _one(con, sql, args=()):
    r = con.execute(sql, args).fetchone()
    return r[0] if r else None


def _ensure_admin(con):
    admin = con.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
    if admin:
        return admin[0]
    cur = con.execute(
        "INSERT INTO users(username,password_hash,display_name,role,active,created_at) "
        "VALUES(?,?,?,?,1,?)",
        ("platform_admin", "!", "平台管理员", "admin", _now()))
    return cur.lastrowid


def _user_map(con):
    return {r["id"]: (r["display_name"] or r["username"] or str(r["id"]))
            for r in con.execute("SELECT id,username,display_name FROM users").fetchall()}


def _user_id(con, name, default):
    if not name:
        return default
    r = con.execute("SELECT id FROM users WHERE display_name=? OR username=? ORDER BY id LIMIT 1",
                    (name, name)).fetchone()
    if r:
        return r[0]
    # 平台侧只传姓名，经典版按姓名补一个内部账号，保证负责人/评审人显示不丢
    cur = con.execute(
        "INSERT INTO users(username,password_hash,display_name,role,active,created_at) "
        "VALUES(?,?,?,?,1,?)", (name, "!", name, "user", _now()))
    return cur.lastrowid


def _clear_classic(con):
    # 只清理由 pull 重建的业务表；report_drafts/campaign_reports/release_notes/
    # defect_deletions/app_settings 在当前原生库没有对应字段，保留避免同步丢数据。
    tables = [
        "execution_attachments", "case_reviewers", "case_review_logs",
        "iteration_case_exclusions", "iteration_cases", "iteration_requirements",
        "test_executions", "transfer_orders", "test_reports",
        "defects", "release_artifacts",
        "test_cases", "test_points", "requirement_items", "rounds", "campaigns",
        "feedbacks",
    ]
    for t in tables:
        try:
            con.execute(f"DELETE FROM {t}")
        except sqlite3.OperationalError:
            pass


def _clear_current(con):
    tables = [
        "qt_exec_attachments", "qt_case_review_logs", "qt_case_reviewers",
        "qt_iter_exclusions", "qt_iter_cases", "qt_iter_reqs", "qt_executions",
        "qt_transfers", "qt_reports", "qt_defects", "qt_artifacts",
        "qt_release_note_drafts", "qt_cases", "qt_points", "qt_requirements",
        "qt_rounds", "qt_campaigns", "qt_feedbacks", "dt_items", "dt_batches",
    ]
    for t in tables:
        try:
            con.execute(f"DELETE FROM {t}")
        except sqlite3.OperationalError:
            pass


def _copy_exec_files(rows, src_root, dst_root):
    os.makedirs(dst_root, exist_ok=True)
    copied = 0
    for r in rows:
        src = src_root / str(r["round_id"]) / str(r["exec_id"]) / r["stored_name"]
        if src.is_file():
            shutil.copy2(src, dst_root / r["stored_name"])
            copied += 1
    return copied


def pull_from_current():
    """当前原生库 → 经典版旧库。"""
    if not CURRENT_DB.is_file():
        raise RuntimeError("当前部门测试库不存在")
    launcher.ensure_started()
    launcher.stop()
    cc = _connect(CURRENT_DB)
    oc = _connect(launcher.DB_PATH)
    try:
        admin = _ensure_admin(oc)
        _clear_classic(oc)
        stats = {}

        camps = cc.execute("SELECT * FROM qt_campaigns ORDER BY id").fetchall()
        for r in camps:
            oc.execute(
                "INSERT INTO campaigns(id,name,description,target_version,plan_release_date,"
                "owner_id,status,created_by,created_at,archived_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["name"], r["description"] or "", r["target_version"] or "",
                 r["plan_release_date"] or "", _user_id(oc, r["owner"], admin),
                 r["status"] or "active", _user_id(oc, r["created_by"], admin),
                 r["created_at"] or _now(), r["archived_at"]))
        stats["campaigns"] = len(camps)

        rounds = cc.execute("SELECT * FROM qt_rounds ORDER BY id").fetchall()
        for r in rounds:
            oc.execute(
                "INSERT INTO rounds(id,name,description,created_by,created_at,campaign_id,"
                "iteration_no,version_no,is_release,start_date,end_date) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["name"], r["description"] or "",
                 _user_id(oc, r["created_by"], admin), r["created_at"] or _now(),
                 r["campaign_id"], r["iteration_no"] or 0, r["version_no"] or "",
                 1 if r["is_release"] else 0, r["start_date"] or "", r["end_date"] or ""))
        stats["rounds"] = len(rounds)

        reqs = cc.execute("SELECT * FROM qt_requirements ORDER BY id").fetchall()
        for r in reqs:
            oc.execute(
                "INSERT INTO requirement_items(id,campaign_id,code,title,description,priority,"
                "req_type,source,system_type,module,developer,tester,acceptance,deleted_at,"
                "deleted_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["campaign_id"], r["code"] or "", r["title"], r["description"] or "",
                 r["priority"] or "中", r["req_type"] or "", r["source"] or "", r["system_type"] or "",
                 r["module"] or "", r["developer"] or "", r["tester"] or "", r["acceptance"] or "",
                 r["deleted_at"], _user_id(oc, r["deleted_by"], None) if r["deleted_by"] else None,
                 r["created_at"] or _now(), r["updated_at"] or _now()))
        stats["requirements"] = len(reqs)

        points = cc.execute("SELECT * FROM qt_points ORDER BY id").fetchall()
        for r in points:
            oc.execute(
                "INSERT INTO test_points(id,campaign_id,code,requirement_id,title,design_method,"
                "expected,deleted_at,deleted_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["campaign_id"], r["code"] or "", r["requirement_id"], r["title"],
                 r["design_method"] or "", r["expected"] or "", r["deleted_at"],
                 _user_id(oc, r["deleted_by"], None) if r["deleted_by"] else None,
                 r["created_at"] or _now(), r["updated_at"] or _now()))
        stats["points"] = len(points)

        cases = cc.execute("SELECT * FROM qt_cases ORDER BY id").fetchall()
        for r in cases:
            oc.execute(
                "INSERT INTO test_cases(id,campaign_id,code,ref_code,title,requirement_id,"
                "test_point_id,priority,case_type,test_env,module,precondition,steps,expected,"
                "review_status,final_reviewed_at,deleted_at,deleted_by,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["campaign_id"], r["code"] or "", r["ref_code"] or "", r["title"],
                 r["requirement_id"] or None, r["point_id"] or None, r["priority"] or "中",
                 r["case_type"] or "", r["test_env"] or "", "", r["precondition"] or "",
                 r["steps"] or "", r["expected"] or "", r["review_status"] or "draft",
                 r["final_reviewed_at"], r["deleted_at"],
                 _user_id(oc, r["deleted_by"], None) if r["deleted_by"] else None,
                 r["created_at"] or _now(), r["updated_at"] or _now()))
        stats["cases"] = len(cases)

        links = cc.execute("SELECT * FROM qt_iter_reqs ORDER BY id").fetchall()
        for r in links:
            oc.execute("INSERT INTO iteration_requirements(id,round_id,requirement_id,covered,updated_at) "
                       "VALUES(?,?,?,?,?)",
                       (r["id"], r["round_id"], r["requirement_id"],
                        1 if r["covered"] else 0, r["updated_at"] or _now()))
        stats["iteration_requirements"] = len(links)

        ilinks = cc.execute("SELECT * FROM qt_iter_cases ORDER BY id").fetchall()
        for r in ilinks:
            oc.execute("INSERT INTO iteration_cases(id,round_id,case_id,created_at) VALUES(?,?,?,?)",
                       (r["id"], r["round_id"], r["case_id"], r["created_at"] or _now()))
        stats["iteration_cases"] = len(ilinks)

        excl = cc.execute("SELECT * FROM qt_iter_exclusions ORDER BY id").fetchall()
        for r in excl:
            oc.execute("INSERT INTO iteration_case_exclusions(id,round_id,case_id,created_at) "
                       "VALUES(?,?,?,?)", (r["id"], r["round_id"], r["case_id"], r["created_at"] or _now()))
        stats["iteration_exclusions"] = len(excl)

        execs = cc.execute("SELECT * FROM qt_executions ORDER BY id").fetchall()
        for r in execs:
            oc.execute(
                "INSERT INTO test_executions(id,round_id,case_id,result,actual,executor,exec_date,"
                "bug_no,defect_status,remark,attachment_name,attachment_path,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["round_id"], r["case_id"], r["result"] or "notrun", r["actual"] or "",
                 r["executor"] or "", r["exec_date"] or "", r["bug_no"] or "",
                 r["defect_status"] or "待修复", r["remark"] or "", "", "",
                 r["updated_at"] or _now()))
        stats["executions"] = len(execs)

        atts = cc.execute(
            "SELECT a.*, e.round_id FROM qt_exec_attachments a "
            "JOIN qt_executions e ON e.id=a.exec_id ORDER BY a.id").fetchall()
        for r in atts:
            oc.execute(
                "INSERT INTO execution_attachments(id,exec_id,file_name,original_name,stored_name,size,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (r["id"], r["exec_id"], r["file_name"] or "", r["original_name"] or "",
                 r["stored_name"] or "", r["size"] or 0, r["created_at"] or _now()))
        stats["execution_attachments"] = len(atts)
        stats["attachment_files"] = _copy_exec_files(
            [dict(r) for r in atts], CURRENT_UPLOADS, CLASSIC_UPLOADS / "executions")

        transfers = cc.execute("SELECT * FROM qt_transfers ORDER BY id").fetchall()
        for r in transfers:
            oc.execute(
                "INSERT INTO transfer_orders(id,round_id,software_version,hw_sn,download_url,"
                "product_manager,test_manager,new_features,new_feature_req_ids,regression_defects,"
                "regression_defect_nos,basic_features,basic_feature_req_ids,focus_points,updated_by,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["round_id"], r["software_version"] or "", r["hw_sn"] or "",
                 r["download_url"] or "", r["product_manager"] or "", r["test_manager"] or "",
                 r["new_features"] or "", r["new_feature_req_ids"] or "", r["regression_defects"] or "",
                 r["regression_defect_nos"] or "", r["basic_features"] or "",
                 r["basic_feature_req_ids"] or "", r["focus_points"] or "", admin,
                 r["updated_at"] or _now()))
        stats["transfers"] = len(transfers)

        reports = cc.execute("SELECT * FROM qt_reports ORDER BY id").fetchall()
        for r in reports:
            oc.execute(
                "INSERT INTO test_reports(id,round_id,title,url,uploaded_by,uploaded_at) "
                "VALUES(?,?,?,?,?,?)",
                (r["id"], r["round_id"], r["title"] or "", r["url"] or "", admin,
                 r["uploaded_at"] or _now()))
        stats["reports"] = len(reports)

        defects = cc.execute("SELECT * FROM qt_defects ORDER BY id").fetchall()
        for r in defects:
            oc.execute(
                "INSERT INTO defects(id,campaign_id,round_id,requirement_id,case_id,test_point_id,"
                "description,zentao_url,status,exec_id,created_by,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["campaign_id"] or None, r["round_id"] or None,
                 r["requirement_id"] or None, r["case_id"] or None, r["point_id"] or None,
                 r["description"] or "", r["zentao_url"] or "", r["status"] or "待修复",
                 r["exec_id"] or None, admin, r["created_at"] or _now(), r["updated_at"] or _now()))
        stats["defects"] = len(defects)

        notes = cc.execute("SELECT * FROM qt_release_note_drafts ORDER BY id").fetchall()
        for r in notes:
            # 经典版还有 optimizations/known_issues/acquire_info 三个原生库没有的字段，
            # 按 campaign 更新共享字段，保留经典版已有内容，避免同步覆盖丢字。
            old = oc.execute("SELECT id FROM release_note_drafts WHERE campaign_id=? "
                             "ORDER BY id LIMIT 1", (r["campaign_id"],)).fetchone()
            if old:
                oc.execute(
                    "UPDATE release_note_drafts SET version_type=?,release_scope=?,overview=?,"
                    "incompatibles=?,upgrade_notes=?,support_info=?,updated_by=?,updated_at=? "
                    "WHERE id=?",
                    (r["version_type"] or "正式版", r["release_scope"] or "",
                     r["overview"] or "", r["incompatibles"] or "",
                     r["upgrade_notes"] or "", r["support_info"] or "", admin,
                     r["updated_at"] or _now(), old["id"]))
            else:
                oc.execute(
                    "INSERT INTO release_note_drafts(campaign_id,version_type,release_scope,overview,"
                    "optimizations,incompatibles,known_issues,upgrade_notes,acquire_info,support_info,"
                    "updated_by,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (r["campaign_id"], r["version_type"] or "正式版",
                     r["release_scope"] or "", r["overview"] or "", "",
                     r["incompatibles"] or "", "", r["upgrade_notes"] or "", "",
                     r["support_info"] or "", admin, r["updated_at"] or _now()))
        stats["release_note_drafts"] = len(notes)

        fbs = cc.execute("SELECT * FROM qt_feedbacks ORDER BY id").fetchall()
        for r in fbs:
            oc.execute(
                "INSERT INTO feedbacks(id,category,content,page_path,contact,status,reply,"
                "created_by,replied_by,replied_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["category"] or "使用问题", r["content"] or "", r["page_path"] or "",
                 r["contact"] or "", r["status"] or "待处理", r["reply"] or "",
                 _user_id(oc, r["created_by"], admin),
                 _user_id(oc, r["replied_by"], admin) if r["replied_by"] else None,
                 r["replied_at"], r["created_at"] or _now()))
        stats["feedbacks"] = len(fbs)

        # 用例会签 / 评审流水：当前按姓名存，经典版按 user_id 存
        for r in cc.execute("SELECT * FROM qt_case_reviewers ORDER BY id").fetchall():
            oc.execute("INSERT INTO case_reviewers(id,case_id,reviewer_id,decision,remark,reviewed_at,created_at) "
                       "VALUES(?,?,?,?,?,?,?)",
                       (r["id"], r["case_id"], _user_id(oc, r["reviewer"], admin),
                        r["decision"] or "pending", r["remark"] or "", r["reviewed_at"],
                        r["created_at"] or _now()))
        for r in cc.execute("SELECT * FROM qt_case_review_logs ORDER BY id").fetchall():
            oc.execute("INSERT INTO case_review_logs(id,case_id,action,operator_id,remark,created_at) "
                       "VALUES(?,?,?,?,?,?)",
                       (r["id"], r["case_id"], r["action"] or "",
                        _user_id(oc, r["operator"], admin), r["remark"] or "",
                        r["created_at"] or _now()))

        # 发布产物：文件从当前 artifacts 目录复制到经典版 uploads/releases
        art_dir = CLASSIC_UPLOADS / "releases"
        os.makedirs(art_dir, exist_ok=True)
        arts = cc.execute("SELECT * FROM qt_artifacts ORDER BY id").fetchall()
        for r in arts:
            src = CURRENT_UPLOADS / "artifacts" / str(r["campaign_id"])
            if r["round_id"]:
                src = src / str(r["round_id"])
            src = src / (r["stored_name"] or "")
            if src.is_file():
                shutil.copy2(src, art_dir / r["stored_name"])
            oc.execute(
                "INSERT INTO release_artifacts(id,campaign_id,round_id,category,file_name,"
                "stored_name,size,uploaded_by,uploaded_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (r["id"], r["campaign_id"], r["round_id"] or None, r["category"] or "发布版本包",
                 r["file_name"] or "", r["stored_name"] or "", r["size"] or 0, admin,
                 r["uploaded_at"] or _now()))
        stats["artifacts"] = len(arts)

        oc.commit()
        stats["admin_id"] = admin
        return stats
    finally:
        cc.close()
        oc.close()
        launcher.ensure_started()


def push_to_current():
    """经典版旧库 → 当前原生库，并重建 dt_* 平台契约投影。"""
    launcher.ensure_started()
    launcher.stop()
    oc = _connect(launcher.DB_PATH)
    cc = _connect(CURRENT_DB)
    try:
        users = _user_map(oc)
        admin = _one(oc, "SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1") or 1
        _clear_current(cc)
        stats = {}

        camps = oc.execute("SELECT * FROM campaigns ORDER BY id").fetchall()
        for r in camps:
            cc.execute(
                "INSERT INTO qt_campaigns(id,name,product_code,target_version,owner,description,"
                "plan_release_date,status,created_by,created_at,archived_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["name"], "", r["target_version"] or "",
                 users.get(r["owner_id"], ""), r["description"] or "",
                 r["plan_release_date"] or "", r["status"] or "active",
                 users.get(r["created_by"], ""), r["created_at"] or _now(),
                 r["archived_at"], r["created_at"] or _now()))
        stats["campaigns"] = len(camps)

        rounds = oc.execute("SELECT * FROM rounds ORDER BY id").fetchall()
        for r in rounds:
            n_exec = _one(oc, "SELECT COUNT(*) FROM test_executions WHERE round_id=? AND result!='notrun'",
                          (r["id"],)) or 0
            status = "已归档" if _one(oc, "SELECT status FROM campaigns WHERE id=?", (r["campaign_id"],)) == "archived" \
                else ("测试中" if n_exec else "准备中")
            cc.execute(
                "INSERT INTO qt_rounds(id,campaign_id,name,description,iteration_no,version_no,"
                "is_release,start_date,end_date,status,conclusion,report_url,report_form,created_by,"
                "created_at,completed_by,completed_at,updated_at,batch_id,case_snapshot) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["campaign_id"], r["name"], r["description"] or "",
                 r["iteration_no"] or 0, r["version_no"] or "", 1 if r["is_release"] else 0,
                 r["start_date"] or "", r["end_date"] or "", status, "", "", "",
                 users.get(r["created_by"], ""), r["created_at"] or _now(), "", None,
                 r["created_at"] or _now(), 0, ""))
        stats["rounds"] = len(rounds)

        reqs = oc.execute("SELECT * FROM requirement_items ORDER BY id").fetchall()
        for r in reqs:
            cc.execute(
                "INSERT INTO qt_requirements(id,campaign_id,code,title,description,priority,req_type,"
                "source,system_type,module,developer,tester,acceptance,demand_no,demand_id,"
                "deleted_at,deleted_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["campaign_id"] or 0, r["code"] or "", r["title"], r["description"] or "",
                 r["priority"] or "中", r["req_type"] or "", r["source"] or "", r["system_type"] or "",
                 r["module"] or "", r["developer"] or "", r["tester"] or "", r["acceptance"] or "",
                 "", 0, r["deleted_at"], users.get(r["deleted_by"], "") if r["deleted_by"] else "",
                 r["created_at"] or _now(), r["updated_at"] or _now()))
        stats["requirements"] = len(reqs)

        points = oc.execute("SELECT * FROM test_points ORDER BY id").fetchall()
        for r in points:
            cc.execute(
                "INSERT INTO qt_points(id,campaign_id,code,requirement_id,title,design_method,expected,"
                "deleted_at,deleted_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["campaign_id"] or 0, r["code"] or "", r["requirement_id"], r["title"],
                 r["design_method"] or "", r["expected"] or "", r["deleted_at"],
                 users.get(r["deleted_by"], "") if r["deleted_by"] else "",
                 r["created_at"] or _now(), r["updated_at"] or _now()))
        stats["points"] = len(points)

        cases = oc.execute("SELECT * FROM test_cases ORDER BY id").fetchall()
        for r in cases:
            cc.execute(
                "INSERT INTO qt_cases(id,campaign_id,code,ref_code,title,requirement_id,point_id,"
                "priority,case_type,test_env,precondition,steps,expected,review_status,"
                "final_reviewed_at,deleted_at,deleted_by,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["campaign_id"] or 0, r["code"] or "", r["ref_code"] or "", r["title"],
                 r["requirement_id"] or 0, r["test_point_id"] or 0, r["priority"] or "中",
                 r["case_type"] or "", r["test_env"] or "", r["precondition"] or "",
                 r["steps"] or "", r["expected"] or "", r["review_status"] or "draft",
                 r["final_reviewed_at"], r["deleted_at"],
                 users.get(r["deleted_by"], "") if r["deleted_by"] else "",
                 r["created_at"] or _now(), r["updated_at"] or _now()))
        stats["cases"] = len(cases)

        for r in oc.execute("SELECT * FROM iteration_requirements ORDER BY id").fetchall():
            cc.execute("INSERT INTO qt_iter_reqs(id,round_id,requirement_id,covered,updated_at) "
                       "VALUES(?,?,?,?,?)",
                       (r["id"], r["round_id"], r["requirement_id"],
                        1 if r["covered"] else 0, r["updated_at"] or _now()))
        for r in oc.execute("SELECT * FROM iteration_cases ORDER BY id").fetchall():
            cc.execute("INSERT INTO qt_iter_cases(id,round_id,case_id,created_at) VALUES(?,?,?,?)",
                       (r["id"], r["round_id"], r["case_id"], r["created_at"] or _now()))
        for r in oc.execute("SELECT * FROM iteration_case_exclusions ORDER BY id").fetchall():
            cc.execute("INSERT INTO qt_iter_exclusions(id,round_id,case_id,created_at) VALUES(?,?,?,?)",
                       (r["id"], r["round_id"], r["case_id"], r["created_at"] or _now()))

        execs = oc.execute("SELECT * FROM test_executions ORDER BY id").fetchall()
        for r in execs:
            cc.execute(
                "INSERT INTO qt_executions(id,round_id,case_id,result,actual,executor,exec_date,"
                "bug_no,defect_status,remark,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["round_id"], r["case_id"], r["result"] or "notrun", r["actual"] or "",
                 r["executor"] or "", r["exec_date"] or "", r["bug_no"] or "",
                 r["defect_status"] or "待修复", r["remark"] or "", r["updated_at"] or _now()))
        stats["executions"] = len(execs)

        atts = oc.execute("SELECT * FROM execution_attachments ORDER BY id").fetchall()
        dst = CURRENT_UPLOADS
        for r in atts:
            src = CLASSIC_UPLOADS / "executions" / (r["stored_name"] or "")
            if src.is_file():
                ex = oc.execute("SELECT round_id,case_id FROM test_executions WHERE id=?",
                                (r["exec_id"],)).fetchone()
                if ex:
                    target = dst / str(ex["round_id"]) / str(r["exec_id"])
                    os.makedirs(target, exist_ok=True)
                    shutil.copy2(src, target / r["stored_name"])
            cc.execute(
                "INSERT INTO qt_exec_attachments(id,exec_id,file_name,original_name,stored_name,size,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (r["id"], r["exec_id"], r["file_name"] or "", r["original_name"] or "",
                 r["stored_name"] or "", r["size"] or 0, r["created_at"] or _now()))
        stats["execution_attachments"] = len(atts)

        for r in oc.execute("SELECT * FROM transfer_orders ORDER BY id").fetchall():
            cc.execute(
                "INSERT INTO qt_transfers(id,round_id,software_version,hw_sn,download_url,"
                "product_manager,test_manager,new_features,new_feature_req_ids,regression_defects,"
                "regression_defect_nos,basic_features,basic_feature_req_ids,focus_points,updated_by,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["round_id"], r["software_version"] or "", r["hw_sn"] or "",
                 r["download_url"] or "", r["product_manager"] or "", r["test_manager"] or "",
                 r["new_features"] or "", r["new_feature_req_ids"] or "", r["regression_defects"] or "",
                 r["regression_defect_nos"] or "", r["basic_features"] or "",
                 r["basic_feature_req_ids"] or "", r["focus_points"] or "",
                 users.get(r["updated_by"], ""), r["updated_at"] or _now()))
        for r in oc.execute("SELECT * FROM test_reports ORDER BY id").fetchall():
            cc.execute("INSERT INTO qt_reports(id,round_id,title,url,uploaded_by,uploaded_at) "
                       "VALUES(?,?,?,?,?,?)",
                       (r["id"], r["round_id"], r["title"] or "", r["url"] or "",
                        users.get(r["uploaded_by"], ""), r["uploaded_at"] or _now()))

        defects = oc.execute("SELECT * FROM defects ORDER BY id").fetchall()
        for r in defects:
            cc.execute(
                "INSERT INTO qt_defects(id,campaign_id,round_id,requirement_id,case_id,point_id,"
                "description,zentao_url,status,exec_id,created_by,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["campaign_id"] or 0, r["round_id"] or 0, r["requirement_id"] or 0,
                 r["case_id"] or 0, r["test_point_id"] or 0, r["description"] or "",
                 r["zentao_url"] or "", r["status"] or "待修复", r["exec_id"] or 0,
                 users.get(r["created_by"], ""), r["created_at"] or _now(), r["updated_at"] or _now()))
        stats["defects"] = len(defects)

        arts = oc.execute("SELECT * FROM release_artifacts ORDER BY id").fetchall()
        for r in arts:
            src = CLASSIC_UPLOADS / "releases" / (r["stored_name"] or "")
            if src.is_file():
                base = CURRENT_UPLOADS / "artifacts" / str(r["campaign_id"])
                if r["round_id"]:
                    base = base / str(r["round_id"])
                os.makedirs(base, exist_ok=True)
                shutil.copy2(src, base / r["stored_name"])
            cc.execute(
                "INSERT INTO qt_artifacts(id,campaign_id,round_id,category,title,file_name,stored_name,"
                "size,note,uploaded_by,uploaded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["campaign_id"], r["round_id"] or 0, r["category"] or "发布版本包",
                 r["file_name"] or "", r["file_name"] or "", r["stored_name"] or "",
                 r["size"] or 0, "", users.get(r["uploaded_by"], ""), r["uploaded_at"] or _now()))
        stats["artifacts"] = len(arts)

        for r in oc.execute("SELECT * FROM release_note_drafts ORDER BY id").fetchall():
            cc.execute(
                "INSERT INTO qt_release_note_drafts(id,campaign_id,version_type,release_scope,overview,"
                "incompatibles,upgrade_notes,support_info,updated_by,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (r["id"], r["campaign_id"], r["version_type"] or "正式版",
                 r["release_scope"] or "", r["overview"] or "", r["incompatibles"] or "",
                 r["upgrade_notes"] or "", r["support_info"] or "",
                 users.get(r["updated_by"], ""), r["updated_at"] or _now()))

        for r in oc.execute("SELECT * FROM feedbacks ORDER BY id").fetchall():
            cc.execute(
                "INSERT INTO qt_feedbacks(id,campaign_id,round_id,category,content,page_path,contact,"
                "status,reply,created_by,replied_by,replied_at,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["id"], 0, 0, r["category"] or "使用问题", r["content"] or "",
                 r["page_path"] or "", r["contact"] or "", r["status"] or "待处理",
                 r["reply"] or "", users.get(r["created_by"], ""),
                 users.get(r["replied_by"], ""), r["replied_at"], r["created_at"] or _now(),
                 r["created_at"] or _now()))

        for r in oc.execute("SELECT * FROM case_reviewers ORDER BY id").fetchall():
            cc.execute("INSERT INTO qt_case_reviewers(id,case_id,reviewer,decision,remark,reviewed_at,created_at) "
                       "VALUES(?,?,?,?,?,?,?)",
                       (r["id"], r["case_id"], users.get(r["reviewer_id"], ""),
                        r["decision"] or "pending", r["remark"] or "", r["reviewed_at"],
                        r["created_at"] or _now()))
        for r in oc.execute("SELECT * FROM case_review_logs ORDER BY id").fetchall():
            cc.execute("INSERT INTO qt_case_review_logs(id,case_id,action,operator,remark,created_at) "
                       "VALUES(?,?,?,?,?,?)",
                       (r["id"], r["case_id"], r["action"] or "",
                        users.get(r["operator_id"], ""), r["remark"] or "",
                        r["created_at"] or _now()))

        cc.commit()
        # 停旧系统后重建 dt_* 投影；sync_round 会按迭代生成批次与需求条目
        try:
            from flask import current_app
            from plugins.quality_testing import qt_db as D
            with current_app.app_context():
                D.ensure()
                for r in cc.execute("SELECT id FROM qt_rounds ORDER BY id").fetchall():
                    D.sync_round(r["id"])
        except Exception as e:
            stats["contract_warning"] = f"业务数据已同步，但批次投影重建失败：{e}"

        stats["dt_batches"] = _one(cc, "SELECT COUNT(*) FROM dt_batches") or 0
        stats["dt_items"] = _one(cc, "SELECT COUNT(*) FROM dt_items") or 0
        stats["reports"] = _one(cc, "SELECT COUNT(*) FROM qt_reports") or 0
        stats["transfers"] = _one(cc, "SELECT COUNT(*) FROM qt_transfers") or 0
        stats["campaigns"] = len(camps)
        return stats
    finally:
        oc.close()
        cc.close()
        launcher.ensure_started()
