# 版本发布说明（Release Notes）
# 版本信息、新增功能、问题修复、需求/缺陷清单由转测记录自动生成；
# 版本概述、兼容性、升级说明、版本获取与技术支持等由用户填写，草稿可反复编辑。
import html
import io
import json
import os
from datetime import datetime

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from sqlalchemy import or_

from models import (Defect, ReleaseNote, ReleaseNoteDraft, RequirementItem,
                    ReportDraft, Round, TestCase, TransferOrder, User)
from overall_report import _dedupe_summary

from storage_paths import UPLOAD_DIR

NOTE_DIR = os.path.join(UPLOAD_DIR, "release_notes")

# 用户填写字段（与 ReleaseNoteDraft 列一一对应）
DRAFT_FIELDS = (
    "version_type", "release_scope", "overview",
    "incompatibles", "upgrade_notes",
    "support_info",
)

# 版本发布说明固定文案
DEFAULT_ACQUIRE_INFO = "请联系我司技术支持人员获取软件版本及升级工具"

# 首次打开时的默认值，用户可修改后保存
DEFAULTS = {
    "version_type": "正式版",
    "release_scope": "全量用户",
    "overview": "",
    "incompatibles": "",
    "upgrade_notes": (
        "1、建议升级前备份模组NV参数配置文件；\n"
        "2、确认升级前版本号不低于version20260715；\n"
        "3、若升级后出现严重问题，请回滚至旧版本，并导入升级前备份的NV参数配置文件"
    ),
    "support_info": (
        "联系人：谭富元\n联系方式：15696267872\n邮箱地址：tanfy@chinasanet.com.cn"
    ),
}

# 新任务无草稿时，从全局最近一次保存的草稿中继承的模板类字段
SAMPLE_FIELDS = ("upgrade_notes", "support_info")


def _e(value) -> str:
    return html.escape(str(value if value is not None else ""))


def _paragraphs(text) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return "<p class='muted'>未填写</p>"
    return "".join(f"<p>{_e(ln)}</p>" for ln in lines)


def _release_round(db, campaign_id: int):
    return (db.query(Round)
            .filter(Round.campaign_id == campaign_id,
                    Round.is_release == True).first())  # noqa: E712


def _rounds(db, campaign_id: int):
    return (db.query(Round).filter(Round.campaign_id == campaign_id)
            .order_by(Round.iteration_no, Round.id).all())


def auto_context(db, campaign) -> dict:
    """汇总转测记录中可自动生成的内容：版本号、需求、缺陷、测试统计"""
    release = _release_round(db, campaign.id)
    rounds = _rounds(db, campaign.id)
    prev = None
    if release:
        for r in rounds:
            if r.id != release.id and (r.iteration_no or 0) < (release.iteration_no or 0):
                prev = r
    reqs = (db.query(RequirementItem)
            .filter(RequirementItem.campaign_id == campaign.id,
                    RequirementItem.deleted_at.is_(None))
            .order_by(RequirementItem.id).all())
    opt_reqs = [r for r in reqs if (r.source or "") != "新增设计"]

    round_ids = [r.id for r in rounds]
    defects = (db.query(Defect).filter(Defect.round_id.in_(round_ids))
               .order_by(Defect.id).all()) if round_ids else []
    round_map = {r.id: r for r in rounds}

    # 已知问题 = 缺陷跟踪中「当前任务」全部迭代缺陷的并集（筛除已解决）
    known = (db.query(Defect)
             .filter(Defect.campaign_id == campaign.id,
                     or_(Defect.status.is_(None), Defect.status != "已解决"))
             .order_by(Defect.id).all())

    # 新增功能 / 问题修复 = 该任务历代迭代转测单勾选内容的并集
    fix_pairs = []
    seen_fix = set()
    new_feature_ids = []
    seen_new_id = set()
    for r in rounds:
        order = (db.query(TransferOrder)
                 .filter(TransferOrder.round_id == r.id)
                 .order_by(TransferOrder.id.desc()).first())
        if not order:
            continue
        # 新增设计：转测单勾选的需求 ID
        try:
            ids = [int(x) for x in json.loads(order.new_feature_req_ids or "[]")]
        except (ValueError, TypeError):
            ids = []
        for rid in ids:
            if rid in seen_new_id:
                continue
            seen_new_id.add(rid)
            new_feature_ids.append(rid)
        # 回归缺陷：转测单勾选的缺陷描述
        if not (order.regression_defect_nos or "").strip():
            continue
        try:
            nos = [str(x).strip() for x in json.loads(order.regression_defect_nos)]
        except (ValueError, TypeError):
            continue
        nos = [x for x in nos if x]
        if not nos:
            continue
        rows = (db.query(Defect)
                .filter(Defect.description.in_(nos),
                        or_(Defect.campaign_id == campaign.id,
                            Defect.campaign_id.is_(None)))
                .order_by(Defect.id).all())
        for d in rows:
            if d.id in seen_fix:
                continue
            seen_fix.add(d.id)
            fix_pairs.append((d, r))

    # 需求库为全局库（含 campaign_id=0 的库需求），勾选 ID 需在全局范围内解析
    req_map = {r.id: r for r in db.query(RequirementItem)
               .filter(RequirementItem.deleted_at.is_(None)).all()}
    new_reqs = [req_map[i] for i in new_feature_ids if i in req_map]
    case_map = {c.id: c for c in db.query(TestCase).all()}
    owner = db.query(User).filter(User.id == campaign.owner_id).first()
    summary = _dedupe_summary(db, rounds)

    # 产品名称取自标记发布迭代的测试报告草稿中保存的产品名称，无草稿则回退到任务名称
    release_draft = None
    if release:
        release_draft = (db.query(ReportDraft)
                         .filter(ReportDraft.round_id == release.id)
                         .order_by(ReportDraft.updated_at.desc(),
                                   ReportDraft.id.desc()).first())
    product_name = ((release_draft.product_name or "").strip() if release_draft
                    and (release_draft.product_name or "").strip()
                    else campaign.name)

    # 版本获取固定为统一提示，不再关联转测单中的获取链接
    acquire_info = DEFAULT_ACQUIRE_INFO

    def defect_row(d):
        req = req_map.get(d.requirement_id)
        case = case_map.get(d.case_id)
        return {
            "no": f"BUG-{d.id:04d}",
            "description": d.description or "",
            "requirement": f"{req.code} {req.title}".strip() if req else "",
            "case": f"{case.code} {case.title}".strip() if case else "",
            "status": d.status or "",
            "zentao": d.zentao_url or "",
        }

    return {
        "product_name": product_name,
        "version_no": ((release.version_no or release.name) if release
                       else (campaign.target_version or "")),
        "previous_version": (prev.version_no or prev.name) if prev else "",
        "release_date": campaign.plan_release_date or datetime.now().strftime("%Y-%m-%d"),
        "acquire_info": acquire_info,
        "owner_name": (owner.display_name or owner.username) if owner else "",
        "iteration_count": len(rounds),
        "requirement_count": len(reqs),
        "case_count": summary["cases"],
        "executed_count": summary["executed"],
        "pass_rate": summary["pass_rate"],
        "new_features": [{"code": r.code or "", "title": r.title or "",
                          "description": r.description or "",
                          "req_type": r.req_type or "",
                          "module": r.module or "", "priority": r.priority or ""}
                         for r in new_reqs],
        "optimizations": [{"code": r.code or "", "title": r.title or "",
                           "module": r.module or "", "source": r.source or ""}
                          for r in opt_reqs],
        "fixes": [
            dict(defect_row(d), version=(
                (round_map[d.round_id].version_no or round_map[d.round_id].name)
                if d.round_id in round_map
                else (r.version_no or r.name)) or "")
            for d, r in fix_pairs
        ],
        "known_issues": [
            dict(defect_row(d), version=(
                (round_map[d.round_id].version_no or round_map[d.round_id].name)
                if d.round_id in round_map else "") or "")
            for d in known
        ],
        "defects": [defect_row(d) for d in defects],
        "release_history": [
            {"version_no": (r.version_no or r.name) or "",
             "release_date": (r.end_date or "")}
            for r in rounds if r.is_release
        ],
    }


def _latest_draft(db, campaign_id: int):
    return (db.query(ReleaseNoteDraft)
            .filter(ReleaseNoteDraft.campaign_id == campaign_id)
            .order_by(ReleaseNoteDraft.id.desc()).first())


def _latest_sample_draft(db):
    """全局最近一次保存的草稿，作为新任务的默认样例"""
    return (db.query(ReleaseNoteDraft)
            .order_by(ReleaseNoteDraft.updated_at.desc(),
                      ReleaseNoteDraft.id.desc()).first())


def _form_dict(db, draft) -> dict:
    if draft:
        # 已有草稿时以用户保存内容为准，允许清空默认值
        return {k: (getattr(draft, k) or "") for k in DRAFT_FIELDS}
    form = dict(DEFAULTS)
    # 无草稿时，模板类字段沿用其他任务最近一次保存的内容
    sample = _latest_sample_draft(db)
    if sample:
        for k in SAMPLE_FIELDS:
            value = (getattr(sample, k) or "").strip()
            if value:
                form[k] = value
    return form


def get_form(db, campaign) -> dict:
    """返回自动生成内容 + 可编辑草稿"""
    return {"auto": auto_context(db, campaign),
            "form": _form_dict(db, _latest_draft(db, campaign.id))}


def save_draft(db, campaign, data: dict, user_id: int):
    draft = _latest_draft(db, campaign.id)
    if not draft:
        draft = ReleaseNoteDraft(campaign_id=campaign.id)
        db.add(draft)
    for k in DRAFT_FIELDS:
        if k in data and data[k] is not None:
            setattr(draft, k, str(data[k]))
    draft.updated_by = user_id
    draft.updated_at = datetime.now()
    db.commit()
    return draft


def build_html(db, campaign, form: dict, generated_at: datetime) -> str:
    ctx = auto_context(db, campaign)

    info_rows = [
        ("产品名称", ctx["product_name"]),
        ("版本号", ctx["version_no"] or "—"),
        ("版本类型", form.get("version_type") or ""),
        ("发布日期", ctx["release_date"]),
        ("发布范围", form.get("release_scope") or ""),
    ]
    info_html = "".join(
        f"<tr><th>{_e(k)}</th><td>{_e(v)}</td></tr>" for k, v in info_rows)

    new_rows = "".join(
        f"<tr><td>{i}</td><td>{_e(x['title'])}</td><td>{_e(x['description'])}</td>"
        f"<td></td></tr>"
        for i, x in enumerate(ctx["new_features"], 1)
    )

    fix_rows = "".join(
        f"<tr><td>{i}</td><td>{_e(x['requirement'])}</td>"
        f"<td>{_e(x['description'])}</td><td></td></tr>"
        for i, x in enumerate(ctx["fixes"], 1)
    )

    known_rows = "".join(
        f"<tr><td>{i}</td><td>{_e(x['requirement'])}</td>"
        f"<td>{_e(x['description'])}</td><td></td></tr>"
        for i, x in enumerate(ctx["known_issues"], 1)
    )

    def table_or_none(rows: str, cols: str, head: str) -> str:
        """表格无数据时仅展示“无”，不输出只有表头的空表"""
        if not rows:
            return "<p>无</p>"
        return (f"<table style=\"table-layout:fixed\"><colgroup>{cols}</colgroup>"
                f"<thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>")

    new_block = table_or_none(
        new_rows,
        '<col style="width:10%"><col style="width:32%">'
        '<col style="width:42%"><col style="width:16%">',
        "<th>序号</th><th>功能名称</th><th>功能描述</th><th>备注</th>")
    fix_block = table_or_none(
        fix_rows,
        '<col style="width:10%"><col style="width:32%">'
        '<col style="width:43%"><col style="width:15%">',
        "<th>序号</th><th>功能名称</th><th>问题描述</th><th>备注</th>")
    known_block = table_or_none(
        known_rows,
        '<col style="width:10%"><col style="width:32%">'
        '<col style="width:43%"><col style="width:15%">',
        "<th>序号</th><th>功能名称</th><th>问题描述</th><th>备注</th>")

    # 附录：发布记录 —— 列出本产品历次发布版本
    vtype = form.get("version_type") or ""
    scope = form.get("release_scope") or ""
    release_rows = "".join(
        f"<tr><td>{i}</td><td>{_e(x['version_no'])}</td><td>{_e(vtype)}</td>"
        f"<td>{_e(scope)}</td><td>{_e(x['release_date'])}</td></tr>"
        for i, x in enumerate(ctx["release_history"], 1)
    ) or (f"<tr><td>1</td><td>{_e(ctx['version_no'])}</td><td>{_e(vtype)}</td>"
          f"<td>{_e(scope)}</td><td>{_e(ctx['release_date'])}</td></tr>")

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>{_e(ctx['version_no'])} 版本发布说明</title>
<style>
body{{font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;background:#f5f7fb;color:#1f2937;margin:0;padding:32px}}
.wrap{{max-width:1080px;margin:0 auto;background:#fff;border-radius:16px;padding:36px;box-shadow:0 6px 24px rgba(15,23,42,.08)}}
h1{{margin:0 0 6px;font-size:26px;text-align:center}}
.sub{{color:#64748b;font-size:13px;margin-bottom:24px;text-align:center}}
h2{{font-size:18px;margin:30px 0 12px;border-left:4px solid #2563eb;padding-left:10px}}
h3{{font-size:14px;margin:18px 0 8px;color:#1e40af}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{border:1px solid #e2e8f0;padding:8px 10px;text-align:left;vertical-align:middle}}
th{{background:#eff6ff;color:#1e40af;white-space:nowrap}}
table.kv th{{width:150px;background:#f8fafc;color:#334155}}
p{{font-size:13px;line-height:1.8;margin:4px 0}}
.muted{{color:#94a3b8}}
.sign{{margin-top:36px;font-size:13px;color:#64748b;border-top:1px solid #e2e8f0;padding-top:16px}}
</style></head><body><div class="wrap">
<h1>{_e(ctx['version_no'])} 版本发布说明</h1>
<div class="sub">版本类型：{_e(form.get('version_type'))} ｜ 发布日期：{_e(ctx['release_date'])} ｜ 生成时间：{_e(generated_at.strftime('%Y-%m-%d %H:%M:%S'))}</div>

<h2>0. 版本信息</h2>
<table class="kv"><tbody>{info_html}</tbody></table>

<h2>1. 版本概述</h2>
{_paragraphs(form.get('overview'))}

<h2>2. 新增功能</h2>
{new_block}

<h2>3. 功能修复</h2>
{fix_block}

<h2>4. 已知问题</h2>
{known_block}

<h2>5. 升级注意事项</h2>
{_paragraphs(form.get('upgrade_notes'))}

<h2>6. 兼容性说明</h2>
{_paragraphs(form.get('incompatibles'))}

<h2>7. 版本获取</h2>
{_paragraphs(ctx['acquire_info'])}

<h2>8. 技术支持</h2>
{_paragraphs(form.get('support_info'))}

<h2>9. 附录：发布记录</h2>
<table style="table-layout:fixed"><colgroup><col style="width:10%"><col style="width:30%"><col style="width:20%"><col style="width:20%"><col style="width:20%"></colgroup><thead><tr><th>序号</th><th>版本号</th><th>版本类型</th><th>发布范围</th><th>发布时间</th></tr></thead>
<tbody>{release_rows}</tbody></table>
</div></body></html>"""


def _doc_paragraphs(doc, text) -> None:
    """按行写入段落；无内容时写入“未填写”占位"""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        run = doc.add_paragraph().add_run("未填写")
        run.italic = True
        return
    for ln in lines:
        doc.add_paragraph(ln)


def _doc_table(doc, headers, rows, widths=None):
    """写入带表头与网格线、列宽固定的表格"""
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    for i, text in enumerate(headers):
        cell = table.rows[0].cells[i]
        cell.text = ""
        cell.paragraphs[0].add_run(str(text)).bold = True
    for values in rows:
        cells = table.add_row().cells
        for i, value in enumerate(values):
            cells[i].text = "" if value is None else str(value)
    if widths:
        for row in table.rows:
            for i, width in enumerate(widths):
                row.cells[i].width = Cm(width)
    return table


def _set_docx_style_font(style, name="微软雅黑") -> None:
    """统一 Word 样式字体，并移除主题字体属性，避免被 Word 主题覆盖"""
    style.font.name = name
    rfonts = style.element.get_or_add_rPr().get_or_add_rFonts()
    for attr in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
        rfonts.attrib.pop(qn(f"w:{attr}"), None)
    rfonts.set(qn("w:eastAsia"), name)


def _set_docx_heading_run_fonts(doc, name="微软雅黑") -> None:
    """逐个标题段落固化字体，确保文档标题与章节标题显示为微软雅黑"""
    for p in doc.paragraphs:
        if p.style.name.startswith(("Title", "Heading")):
            for run in p.runs:
                run.font.name = name
                run._element.get_or_add_rPr().get_or_add_rFonts().set(
                    qn("w:eastAsia"), name)


def build_docx(db, campaign, form: dict, generated_at: datetime) -> Document:
    """生成可二次编辑的 Word 文档（结构与 HTML 版一致）"""
    ctx = auto_context(db, campaign)
    doc = Document()
    _set_docx_style_font(doc.styles["Normal"])
    doc.styles["Normal"].font.size = Pt(10.5)
    _set_docx_style_font(doc.styles["Title"])
    for name in ("Heading 1", "Heading 2", "Heading 3"):
        _set_docx_style_font(doc.styles[name])

    doc.add_heading(f"{ctx['version_no']} 版本发布说明", level=0).alignment = (
        WD_ALIGN_PARAGRAPH.CENTER)
    meta = doc.add_paragraph(
        f"版本类型：{form.get('version_type') or ''} ｜ "
        f"发布日期：{ctx['release_date']} ｜ "
        f"生成时间：{generated_at.strftime('%Y-%m-%d %H:%M:%S')}")
    meta.alignment = WD_ALIGN_PARAGRAPH.CENTER

    doc.add_heading("0. 版本信息", level=1)
    info_rows = [
        ("产品名称", ctx["product_name"]),
        ("版本号", ctx["version_no"] or "—"),
        ("版本类型", form.get("version_type") or ""),
        ("发布日期", ctx["release_date"]),
        ("发布范围", form.get("release_scope") or ""),
    ]
    _doc_table(doc, ["项目", "内容"], info_rows, widths=[4.0, 12.0])

    doc.add_heading("1. 版本概述", level=1)
    _doc_paragraphs(doc, form.get("overview"))

    doc.add_heading("2. 新增功能", level=1)
    new_rows = [(i, r["title"], r["description"], "")
                for i, r in enumerate(ctx["new_features"], 1)]
    if new_rows:
        _doc_table(doc, ["序号", "功能名称", "功能描述", "备注"],
                   new_rows, widths=[1.4, 4.8, 7.0, 2.8])
    else:
        doc.add_paragraph("无")

    doc.add_heading("3. 功能修复", level=1)
    fix_rows = [(i, r["requirement"], r["description"], "")
                for i, r in enumerate(ctx["fixes"], 1)]
    if fix_rows:
        _doc_table(doc, ["序号", "功能名称", "问题描述", "备注"],
                   fix_rows, widths=[1.4, 4.8, 7.0, 2.8])
    else:
        doc.add_paragraph("无")

    doc.add_heading("4. 已知问题", level=1)
    known_rows = [(i, r["requirement"], r["description"], "")
                  for i, r in enumerate(ctx["known_issues"], 1)]
    if known_rows:
        _doc_table(doc, ["序号", "功能名称", "问题描述", "备注"],
                   known_rows, widths=[1.4, 4.8, 7.0, 2.8])
    else:
        doc.add_paragraph("无")

    doc.add_heading("5. 升级注意事项", level=1)
    _doc_paragraphs(doc, form.get("upgrade_notes"))

    doc.add_heading("6. 兼容性说明", level=1)
    _doc_paragraphs(doc, form.get("incompatibles"))

    doc.add_heading("7. 版本获取", level=1)
    _doc_paragraphs(doc, ctx["acquire_info"])

    doc.add_heading("8. 技术支持", level=1)
    _doc_paragraphs(doc, form.get("support_info"))

    doc.add_heading("9. 附录：发布记录", level=1)
    vtype = form.get("version_type") or ""
    scope = form.get("release_scope") or ""
    release_rows = [
        (i, r["version_no"], vtype, scope, r["release_date"])
        for i, r in enumerate(ctx["release_history"], 1)
    ] or [(1, ctx["version_no"], vtype, scope, ctx["release_date"])]
    _doc_table(
        doc, ["序号", "版本号", "版本类型", "发布范围", "发布时间"],
        release_rows, widths=[1.4, 4.8, 3.3, 3.3, 3.2])

    _set_docx_heading_run_fonts(doc)
    return doc


def release_note_title(db, campaign) -> str:
    """发布说明标题：标记发布迭代的版本号 + 固定后缀"""
    release = _release_round(db, campaign.id)
    version_no = ((release.version_no or release.name) if release
                  else (campaign.target_version or ""))
    return f"{version_no} 版本发布说明"


def render_release_note_docx(db, campaign, user_id, data: dict | None = None) -> bytes:
    """保存草稿并渲染 Word 文档（内存返回，不影响现有 HTML 归档）"""
    if data:
        save_draft(db, campaign, data, user_id)
    form = _form_dict(db, _latest_draft(db, campaign.id))
    doc = build_docx(db, campaign, form, datetime.now())
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def generate_release_note(db, campaign, user_id, data: dict | None = None):
    """保存草稿 → 生成 HTML 落盘 → 登记 ReleaseNote，返回记录"""
    if data:
        save_draft(db, campaign, data, user_id)
    form = _form_dict(db, _latest_draft(db, campaign.id))
    os.makedirs(NOTE_DIR, exist_ok=True)
    now = datetime.now()
    content = build_html(db, campaign, form, now)
    file_name = f"release_note_{campaign.id}_{now:%Y%m%d%H%M%S%f}.html"
    with open(os.path.join(NOTE_DIR, file_name), "w", encoding="utf-8") as f:
        f.write(content)
    release = _release_round(db, campaign.id)
    version_no = ((release.version_no or release.name) if release
                  else (campaign.target_version or ""))
    note = ReleaseNote(campaign_id=campaign.id,
                       title=f"{version_no} 版本发布说明",
                       file_name=file_name, generated_by=user_id,
                       generated_at=now)
    db.add(note)
    db.commit()
    return note
