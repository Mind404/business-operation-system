# 版本测试报告 Word 导出：与 HTML 报告同源数据，标题/章节使用微软雅黑，支持二次编辑
from datetime import datetime
from io import BytesIO

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt
from sqlalchemy import or_

from models import Campaign, TestCase, TestExecution, TransferOrder, Defect
from services import scope_requirement_ids, scope_case_ids, manual_case_ids
from soft_delete import active_cases
from release_note import (_doc_table, _set_docx_style_font,
                          _set_docx_heading_run_fonts)

RESULT_LABELS = {"pass": "通过", "fail": "未通过", "blocked": "阻塞"}


def _cell_text(value) -> str:
    text = str(value if value is not None else "").strip()
    return text or "未填写"


def build_report_docx(db, r, data, user, scope_text: dict) -> bytes:
    """生成 Word 测试报告：统计口径与 HTML 报告一致，返回文件字节"""
    campaign = db.query(Campaign).filter(Campaign.id == r.campaign_id).first()
    order = db.query(TransferOrder).filter(TransferOrder.round_id == r.id).first()

    _, _, scope_ids = scope_requirement_ids(db, r)
    case_ids = scope_case_ids(db, r, scope_ids)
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

    exec_ids = [e.id for e in execs]
    defect_filter = Defect.round_id == r.id
    if exec_ids:
        defect_filter = or_(defect_filter, Defect.exec_id.in_(exec_ids))
    defects = db.query(Defect).filter(defect_filter).order_by(Defect.id).all()

    # 用例明细：范围用例 + 有效手动增补，含未执行（与迭代页口径一致）
    all_case_ids = set(case_ids) | manual_case_ids(db, r)
    detail_cases = (db.query(TestCase)
                    .filter(TestCase.id.in_(all_case_ids), active_cases())
                    .order_by(TestCase.id).all()) if all_case_ids else []
    exec_map = {e.case_id: e for e in db.query(TestExecution)
                .filter(TestExecution.round_id == r.id).all()}
    case_map = {c.id: c for c in detail_cases}

    title = (data.report_title.strip()
             or f"{r.version_no or r.name} 版本测试报告")
    writer = data.writer.strip() or user.display_name
    period = f"{r.start_date or '—'} ~ {r.end_date or '—'}"
    now = datetime.now()

    doc = Document()
    _set_docx_style_font(doc.styles["Normal"])
    doc.styles["Normal"].font.size = Pt(10.5)
    _set_docx_style_font(doc.styles["Title"])
    for name in ("Heading 1", "Heading 2", "Heading 3"):
        _set_docx_style_font(doc.styles[name])

    doc.add_heading(title, level=0).alignment = WD_ALIGN_PARAGRAPH.CENTER
    meta = doc.add_paragraph(
        f"报告日期：{now:%Y-%m-%d} ｜ 所属任务：{campaign.name if campaign else ''}"
        f" ｜ 迭代版本：{r.version_no or r.name}")
    meta.alignment = WD_ALIGN_PARAGRAPH.CENTER

    doc.add_heading("一、基本信息", level=1)
    _doc_table(doc, ["项目", "内容"], [
        ("产品名称", _cell_text(data.product_name)),
        ("所属任务", _cell_text(campaign.name if campaign else "")),
        ("硬件型号", _cell_text(order.hw_sn if order else "")),
        ("迭代版本", _cell_text(r.version_no or r.name)),
        ("迭代周期", _cell_text(period)),
    ], widths=[4.0, 12.0])

    doc.add_heading("二、测试范围", level=1)
    _doc_table(doc, ["项目", "内容"], [
        ("新增设计", _cell_text(scope_text.get("new_features"))),
        ("回归缺陷", _cell_text(scope_text.get("regression_defects"))),
        ("基线功能", _cell_text(scope_text.get("basic_features"))),
    ], widths=[4.0, 12.0])

    doc.add_heading("三、用例执行明细", level=1)
    detail_rows = []
    for c in detail_cases:
        e = exec_map.get(c.id)
        detail_rows.append((
            c.title or "",
            c.priority or "—",
            c.case_type or "—",
            c.test_env or "—",
            RESULT_LABELS.get(e.result, "未执行") if e else "未执行",
            (e.executor or "—") if e else "—",
            (e.exec_date or "—") if e else "—",
        ))
    if detail_rows:
        _doc_table(doc, ["用例标题", "优先级", "用例类型", "测试环境",
                         "测试结果", "执行人", "执行日期"],
                   detail_rows, widths=[4.2, 1.6, 2.0, 2.4, 1.8, 2.0, 2.0])
    else:
        doc.add_paragraph("无")

    doc.add_heading("四、执行结果统计", level=1)
    _doc_table(doc, ["执行总数", "通过", "未通过", "阻塞", "未执行", "通过率"],
               [(total, passed, failed, blocked, notrun, f"{pass_rate}%")],
               widths=[2.7, 2.7, 2.7, 2.7, 2.7, 2.7])

    doc.add_heading(f"五、缺陷清单（{len(defects)} 项）", level=1)
    defect_rows = []
    for d in defects:
        cid = d.case_id or next(
            (e.case_id for e in execs if e.id == d.exec_id), None)
        defect_rows.append((
            f"BUG-{d.id:04d}",
            d.description or "",
            d.status or "待修复",
            case_map[cid].title if cid in case_map else "",
        ))
    if defect_rows:
        _doc_table(doc, ["缺陷编号", "缺陷描述", "状态", "关联用例"],
                   defect_rows, widths=[2.6, 8.0, 2.4, 3.0])
    else:
        doc.add_paragraph("无")

    doc.add_heading("六、测试结论", level=1)
    _doc_table(doc, ["项目", "内容"], [
        ("测试结论", _cell_text(data.conclusion)),
        ("风险与建议", _cell_text(data.risks)),
        ("备注", _cell_text(data.remark)),
    ], widths=[4.0, 12.0])

    sign = doc.add_paragraph(
        f"编写人：{writer} ｜ 审核人：{data.reviewer or ''}"
        f" ｜ 批准人：{data.approver or ''}")
    sign.alignment = WD_ALIGN_PARAGRAPH.CENTER

    _set_docx_heading_run_fonts(doc)
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()
