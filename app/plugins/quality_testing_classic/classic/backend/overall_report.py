# 转测任务总体测试报告：汇总多轮迭代测试情况，标记发布时自动生成
import html
import os
from datetime import datetime

from models import CampaignReport, Defect, RequirementItem, TestCase, TestExecution, User
from services import (EXECUTED_RESULTS, campaign_iterations, iteration_stats,
                      scope_case_ids, scope_requirement_ids)

from storage_paths import UPLOAD_DIR

REPORT_DIR = os.path.join(UPLOAD_DIR, "overall_reports")


def _e(value) -> str:
    return html.escape(str(value if value is not None else ""))


def _dedupe_summary(db, rounds) -> dict:
    """跨迭代按用例去重的汇总口径：
    - 用例数 = 各迭代测试范围用例的并集（同一用例多迭代只计一次）
    - 通过/失败/阻塞 = 每个用例取最新一次有效执行结果（按执行日期、ID 排序）
    - 未执行 = 并集用例数 - 已执行用例数
    """
    scope = set()
    for r in rounds:
        scope |= scope_case_ids(db, r, scope_requirement_ids(db, r)[2])
    latest = {}
    round_ids = [r.id for r in rounds]
    if round_ids and scope:
        for e in (db.query(TestExecution)
                  .filter(TestExecution.round_id.in_(round_ids),
                          TestExecution.case_id.in_(scope),
                          TestExecution.result.in_(EXECUTED_RESULTS)).all()):
            key = (e.exec_date or "", e.id)
            if e.case_id not in latest or key > latest[e.case_id][0]:
                latest[e.case_id] = (key, e.result)
    results = [res for _, res in latest.values()]
    executed = len(results)
    passed = results.count("pass")
    return {
        "cases": len(scope), "executed": executed, "pass": passed,
        "pass_rate": round(passed / executed * 100, 1) if executed else 0.0,
    }


def _build_html(db, campaign, rounds, generated_at, owner_name=""):
    # 缺陷只统计本任务各迭代下的记录，未关联版本的缺陷不计入，保证每轮缺陷列与累计缺陷数口径一致
    round_ids = [r.id for r in rounds]
    defects = (db.query(Defect).filter(Defect.round_id.in_(round_ids))
               .order_by(Defect.id).all()) if round_ids else []
    bug_by_round = {}
    for d in defects:
        bug_by_round[d.round_id] = bug_by_round.get(d.round_id, 0) + 1
    rows = []
    for r in rounds:
        st = iteration_stats(db, r)
        bug_count = bug_by_round.get(r.id, 0)
        rows.append(
            "<tr>"
            f"<td>第 {r.iteration_no} 轮</td><td>{_e(r.version_no or r.name)}</td>"
            f"<td>{_e(r.start_date)} ~ {_e(r.end_date)}</td>"
            f"<td>{st['covered_requirement_count']}</td>"
            f"<td>{st['test_point_count']}</td><td>{st['case_count']}</td>"
            f"<td>{st['execution_count']}</td>"
            f"<td class='ok'>{st['pass_count']}</td>"
            f"<td class='bad'>{st['fail_count']}</td>"
            f"<td>{st['blocked_count']}</td>"
            f"<td>{st['notrun_count']}</td>"
            f"<td>{st['pass_rate']}%</td><td>{bug_count}</td>"
            "</tr>")
    summary = _dedupe_summary(db, rounds)
    total_cases = summary["cases"]
    total_exec = summary["executed"]
    pass_rate = summary["pass_rate"]

    defects = (db.query(Defect).filter(Defect.round_id.in_(round_ids))
               .order_by(Defect.id).all()) if round_ids else []
    req_map = {x.id: x for x in db.query(RequirementItem).all()}
    case_map = {x.id: x for x in db.query(TestCase).all()}
    round_map = {r.id: r for r in rounds}
    defect_rows = []
    for d in defects:
        req = req_map.get(d.requirement_id)
        case = case_map.get(d.case_id)
        r = round_map.get(d.round_id)
        zentao = (f"<a href='{_e(d.zentao_url)}' target='_blank'>查看</a>"
                  if d.zentao_url else "")
        defect_rows.append(
            "<tr>"
            f"<td>BUG-{d.id:04d}</td>"
            f"<td>{_e(r.version_no if r else '')}</td>"
            f"<td>{_e(req.code if req else '')} {_e(req.title if req else '')}</td>"
            f"<td>{_e(case.code if case else '')} {_e(case.title if case else '')}</td>"
            f"<td class='desc'>{_e(d.description)}</td>"
            f"<td>{_e(d.status)}</td><td>{zentao}</td>"
            "</tr>")

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>{_e(campaign.name)} 总体测试报告</title>
<style>
body{{font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;background:#f5f7fb;color:#1f2937;margin:0;padding:32px}}
.wrap{{max-width:1180px;margin:0 auto;background:#fff;border-radius:16px;padding:36px;box-shadow:0 6px 24px rgba(15,23,42,.08)}}
h1{{margin:0 0 6px;font-size:26px}} .sub{{color:#64748b;font-size:13px;margin-bottom:24px}}
h2{{font-size:18px;margin:32px 0 12px;border-left:4px solid #2563eb;padding-left:10px}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{border:1px solid #e2e8f0;padding:8px 10px;text-align:left;vertical-align:top}}
th{{background:#eff6ff;color:#1e40af;white-space:nowrap}}
.ok{{color:#15803d;font-weight:600}} .bad{{color:#b91c1c;font-weight:600}}
.kpis{{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:8px}}
.kpi{{flex:1 1 150px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:14px}}
.kpi b{{display:block;font-size:22px;color:#1d4ed8}} .kpi span{{font-size:12px;color:#64748b}}
.desc{{max-width:320px;word-break:break-all}}
a{{color:#2563eb}}
</style></head><body><div class="wrap">
<h1>{_e(campaign.name)} — 总体测试报告</h1>
<div class="sub">负责人：{_e(owner_name)} ｜ 计划发布日期：{_e(campaign.plan_release_date or '')} ｜ 生成时间：{_e(generated_at)} ｜ 迭代轮次数：{len(rounds)}</div>
<div class="kpis">
<div class="kpi"><b>{len(rows)}</b><span>测试轮次</span></div>
<div class="kpi"><b>{total_cases}</b><span>累计测试用例</span></div>
<div class="kpi"><b>{total_exec}</b><span>累计执行用例</span></div>
<div class="kpi"><b>{pass_rate}%</b><span>累计通过率</span></div>
<div class="kpi"><b>{len(defects)}</b><span>累计缺陷数</span></div>
</div>
<h2>多轮迭代测试情况</h2>
<div class="sub" style="margin:-8px 0 10px">每轮数据按该迭代有效执行记录统计；顶部 KPI 按用例跨迭代去重。</div>
<table><thead><tr>
<th>轮次</th><th>版本</th><th>周期</th><th>覆盖需求</th><th>测试点</th><th>用例</th>
<th>执行</th><th>PASS</th><th>FAIL</th><th>BLOCK</th><th>未执行</th><th>通过率</th><th>缺陷</th>
</tr></thead><tbody>{''.join(rows) or '<tr><td colspan="13">暂无迭代数据</td></tr>'}</tbody></table>
<h2>缺陷清单</h2>
<table><thead><tr><th>缺陷编号</th><th>迭代</th><th>关联需求</th><th>关联用例</th><th>缺陷描述</th><th>状态</th><th>禅道</th></tr></thead>
<tbody>{''.join(defect_rows) or '<tr><td colspan="7">暂无缺陷记录</td></tr>'}</tbody></table>
</div></body></html>"""


def generate_campaign_report(db, campaign, user_id=None):
    """生成总体测试报告并落盘，返回 CampaignReport 记录"""
    os.makedirs(REPORT_DIR, exist_ok=True)
    rounds = campaign_iterations(db, campaign.id)
    generated_at = datetime.now()
    owner = db.query(User).filter(User.id == campaign.owner_id).first()
    owner_name = (owner.display_name or owner.username) if owner else ""
    content = _build_html(db, campaign, rounds,
                          generated_at.strftime("%Y-%m-%d %H:%M:%S"), owner_name)
    file_name = f"overall_{campaign.id}_{generated_at.strftime('%Y%m%d%H%M%S')}.html"
    with open(os.path.join(REPORT_DIR, file_name), "w", encoding="utf-8") as f:
        f.write(content)
    report = CampaignReport(campaign_id=campaign.id,
                            title=f"{campaign.name} 总体测试报告 {generated_at.strftime('%Y%m%d')}",
                            file_name=file_name, generated_by=user_id,
                            generated_at=generated_at)
    db.add(report)
    db.commit()
    return report
