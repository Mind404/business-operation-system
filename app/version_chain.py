# -*- coding: utf-8 -*-
"""v17.8.7 版本全链路服务。

一条版本主线：
需求工单（登记/评审/方案） -> 版本规划（需求范围） -> WBS（需求展开成父任务）
-> 部门测试（转测单/被测文件/执行/缺陷） -> 版本发布评审。

这里只放跨插件读取和“WBS 发起转测”这一段的落库逻辑，路由层负责权限和跳转。
"""
from __future__ import annotations

try:
    from timeutil import now_str as _bos_now
    from timeutil import today_str as _bos_today
    from timeutil import fmt as bos_fmt
    from timeutil import TS as BOS_TS
except ImportError:
    from app.timeutil import now_str as _bos_now, today_str as _bos_today, fmt as bos_fmt, TS as BOS_TS

# v17.11.4.0：WBS 完成判定统一（已取消不算完成，也不进完成率分母）
try:
    from status_rules import wbs_cancelled, wbs_done
except ImportError:  # 兼容以包方式启动
    from app.status_rules import wbs_cancelled, wbs_done


import json
import sqlite3
from datetime import datetime

from flask import current_app
from plugin_system import get_plugin_db


def _now():
    return _bos_now()


def _main_db():
    # v17.9.50.0：原来每次调用都新开一条主库连接（一页里被 wbs_tasks_all / 快照反复调到）。
    # 改成复用请求级连接，close() 变空操作，由请求结束统一释放。
    try:
        return get_plugin_db(None)
    except Exception:
        con = sqlite3.connect(current_app.config['DATABASE'], timeout=5.0)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA busy_timeout = 5000')
        return con


def _memo(key, factory):
    """同一请求内只算一次（版本快照、WBS 全表这类重复调用）。"""
    try:
        from flask import g, has_app_context
        if not has_app_context():
            return factory()
        store = getattr(g, '_vc_memo', None)
        if store is None:
            store = {}
            setattr(g, '_vc_memo', store)
        if key not in store:
            store[key] = factory()
        return store[key]
    except Exception:
        return factory()


def _rows(cur):
    return [dict(r) for r in cur.fetchall()]


def _chunks(items, n=800):
    items = list(items)
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _demand_db():
    try:
        return get_plugin_db('demand_order')
    except Exception:
        return None


def _ensure_cross_plugin_schema():
    """版本页可能先于需求工单/部门测试被打开：先补齐本版新增列，避免老库 500。"""
    try:
        from plugins.demand_order import routes as demand_routes
        demand_routes._ensure_tables()
    except Exception:
        pass
    try:
        from test_design import ensure as ensure_test_design
        ensure_test_design()
    except Exception:
        pass


def demands_of_version(version_no, product_code='', include_closed=False):
    """版本范围内的需求工单。默认排除“已关闭/评审不做”的需求。"""
    _ensure_cross_plugin_schema()
    con = _demand_db()
    if con is None or not (version_no or '').strip():
        return []
    sql = ('SELECT id, no, title, description, acceptance, status, review_result, priority, '
           'demand_type, source, product_code, lead_group, dev_group, dev_owner, owner, scheme_owner, '
           'version_no, version_product, expected_date, created_at, '
           '(SELECT s.dev_plan FROM demand_order_schemes s WHERE s.order_id=demand_order_orders.id '
           ' ORDER BY COALESCE(s.is_current,0) DESC, s.id DESC LIMIT 1) AS dev_plan, '
           '(SELECT s.change_scope FROM demand_order_schemes s WHERE s.order_id=demand_order_orders.id '
           ' ORDER BY COALESCE(s.is_current,0) DESC, s.id DESC LIMIT 1) AS change_scope, '
           '(SELECT s.test_scope FROM demand_order_schemes s WHERE s.order_id=demand_order_orders.id '
           ' ORDER BY COALESCE(s.is_current,0) DESC, s.id DESC LIMIT 1) AS test_scope, '
           '(SELECT s.qa_test_points FROM demand_order_schemes s WHERE s.order_id=demand_order_orders.id '
           ' ORDER BY COALESCE(s.is_current,0) DESC, s.id DESC LIMIT 1) AS qa_test_points, '
           '(SELECT s.self_test_points FROM demand_order_schemes s WHERE s.order_id=demand_order_orders.id '
           ' ORDER BY COALESCE(s.is_current,0) DESC, s.id DESC LIMIT 1) AS self_test_points '
           'FROM demand_order_orders WHERE version_no=?')
    params = [version_no.strip()]
    if (product_code or '').strip():
        # v17.8.20：版本号可能跨产品重复，空 version_product 不能再把所有产品的同号需求
        # 都算进来；只有在需求自身 product_code 也匹配时才按历史数据兼容。
        sql += (" AND (version_product=?"
                " OR (COALESCE(version_product,'')='' AND COALESCE(product_code,'')=?))")
        params.extend([product_code.strip(), product_code.strip()])
    sql += ' ORDER BY id'
    rows = _rows(con.execute(sql, tuple(params)))
    if include_closed:
        return rows
    closed_status = {'已关闭'}
    closed_review = {'不做', '不通过', '驳回', '已拒绝'}
    return [r for r in rows
            if (r.get('status') or '') not in closed_status
            and (r.get('review_result') or '') not in closed_review]


def demand_version_map(demand_nos):
    """按需求单号取它当前所在的版本，供 WBS 任务“跟随需求”使用。"""
    nos = [x for x in dict.fromkeys(demand_nos or []) if x]
    if not nos:
        return {}
    con = _demand_db()
    if con is None:
        return {}
    out = {}
    for part in _chunks(nos):
        marks = ','.join('?' * len(part))
        rows = con.execute(
            'SELECT no, version_no, version_product FROM demand_order_orders WHERE no IN (%s)' % marks,
            tuple(part)).fetchall()
        for r in rows:
            out[r['no']] = {'version_no': r['version_no'] or '',
                            'version_product': r['version_product'] or ''}
    return out


def wbs_tasks_all():
    """全部 WBS 任务（含未挂需求的版本交付任务），用于按版本汇总。"""
    return [dict(t) for t in _memo('wbs_tasks_all', _wbs_tasks_all_raw)]


def _wbs_tasks_all_raw():
    con = _main_db()
    try:
        rows = con.execute(
            'SELECT id, project_id, wbs_code, parent_id, name, owner, collaborators, status, progress, '
            'approval_status, demand_no, version_no, version_product, '
            'COALESCE(version_mode,"demand") AS version_mode, task_type '
            'FROM wbs_tasks ORDER BY project_id, sort_order, id').fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        con.close()


def _task_version(t, by_id, dmap):
    """沿父任务向上解析生效版本；兼容历史 version_mode='version' 的写法。"""
    seen = set()
    cur = t
    while cur and cur.get('id') not in seen:
        seen.add(cur.get('id'))
        mode = (cur.get('version_mode') or 'demand').strip()
        if mode == 'none':
            return '', ''
        if mode in ('explicit', 'version') and (cur.get('version_no') or '').strip():
            return cur['version_no'].strip(), (cur.get('version_product') or '').strip()
        if (cur.get('demand_no') or '').strip():
            d = dmap.get(cur['demand_no'].strip()) or {}
            if (d.get('version_no') or '').strip():
                return d['version_no'].strip(), (d.get('version_product') or '').strip()
        cur = by_id.get(cur.get('parent_id')) if cur.get('parent_id') else None
    return '', ''


def _task_demand_no(t, by_id):
    """子任务没填需求号时，沿父任务继承，保证按需求统计不漏。"""
    seen = set()
    cur = t
    while cur and cur.get('id') not in seen:
        seen.add(cur.get('id'))
        dno = (cur.get('demand_no') or '').strip()
        if dno:
            return dno
        cur = by_id.get(cur.get('parent_id')) if cur.get('parent_id') else None
    return ''


def wbs_tasks_of_version(version_no, product_code=''):
    """本版本的全部 WBS 任务：需求交付任务 + 直接挂版本的交付任务，按父子继承版本。"""
    key = ('wbs_of_version', (version_no or '').strip(), (product_code or '').strip())
    return [dict(t) for t in _memo(key, lambda: _wbs_tasks_of_version_raw(version_no, product_code))]


def _wbs_tasks_of_version_raw(version_no, product_code=''):
    tasks = wbs_tasks_all()
    if not tasks:
        return []
    by_id = {t['id']: t for t in tasks}
    dmap = demand_version_map([(t.get('demand_no') or '') for t in tasks])
    out = []
    for t in tasks:
        vno, vprod = _task_version(t, by_id, dmap)
        if vno == (version_no or '').strip() and (not product_code or vprod == product_code.strip()):
            out.append(t)
    return out


def wbs_tasks_of_demands(demand_nos):
    """按需求单号取 WBS 任务。返回全部层级，调用方自行决定父/叶口径。"""
    nos = [x for x in dict.fromkeys(demand_nos or []) if x]
    if not nos:
        return []
    con = _main_db()
    try:
        out = []
        for part in _chunks(nos):
            marks = ','.join('?' * len(part))
            rows = con.execute(
                'SELECT id, project_id, wbs_code, parent_id, name, owner, collaborators, status, progress, '
                'approval_status, demand_no, version_no, version_product, COALESCE(version_mode,"demand") AS version_mode '
                'FROM wbs_tasks WHERE demand_no IN (%s) ORDER BY project_id, sort_order, id' % marks,
                tuple(part)).fetchall()
            out.extend(dict(r) for r in rows)
        return out
    finally:
        con.close()


def wbs_summary(demand_nos, version_no='', product_code=''):
    """版本 WBS 进度：按“叶子任务”统计，父任务只是汇总。

    同时区分需求交付任务与版本级交付任务：需求任务决定能否转测，
    版本级交付任务（客户验证包、发布材料）只展示进度，不阻塞测试。
    """
    tasks = (wbs_tasks_of_version(version_no, product_code)
             if (version_no or '').strip() else wbs_tasks_of_demands(demand_nos))
    parents = {t['id'] for t in tasks if any(x.get('parent_id') == t['id'] for x in tasks)}
    leaves = [t for t in tasks if t['id'] not in parents]
    by_id = {t['id']: t for t in tasks}
    # v17.11.4.0：已取消的任务算“已结束”，不算完成，也不进完成率分母，
    # 避免“版本页 100%、项目页还没完成”或者“取消的任务把完成率拖低”。
    cancelled = [t for t in leaves if wbs_cancelled(t.get('status'))]
    active = [t for t in leaves if not wbs_cancelled(t.get('status'))]
    by_demand = {}
    for t in active:
        dno = _task_demand_no(t, by_id)
        if not dno:
            continue
        d = by_demand.setdefault(dno, {'total': 0, 'done': 0, 'pending': 0, 'cancelled': 0,
                                       'pending_approval': 0, 'owners': []})
        d['total'] += 1
        if wbs_done(t.get('status'), t.get('progress')):
            d['done'] += 1
        else:
            d['pending'] += 1
            if t.get('owner') and t['owner'] not in d['owners']:
                d['owners'].append(t['owner'])
        if (t.get('approval_status') or '已通过') == '待审批':
            d['pending_approval'] += 1
    for t in cancelled:
        dno = _task_demand_no(t, by_id)
        if not dno:
            continue
        d = by_demand.setdefault(dno, {'total': 0, 'done': 0, 'pending': 0, 'cancelled': 0,
                                       'pending_approval': 0, 'owners': []})
        d['cancelled'] += 1
    demand_leaves = [t for t in active if _task_demand_no(t, by_id)]
    version_leaves = [t for t in active if not _task_demand_no(t, by_id)]
    demand_done = sum(1 for t in demand_leaves if wbs_done(t.get('status'), t.get('progress')))
    version_done = sum(1 for t in version_leaves if wbs_done(t.get('status'), t.get('progress')))
    total = len(active)
    done = sum(1 for t in active if wbs_done(t.get('status'), t.get('progress')))
    return {
        'tasks': active,
        'all_tasks': tasks,
        'cancelled': len(cancelled),
        'all_total': len(leaves),
        'total': total,
        'done': done,
        'pending': total - done,
        'demand_total': len(demand_leaves),
        'demand_done': demand_done,
        'demand_pending': len(demand_leaves) - demand_done,
        'version_total': len(version_leaves),
        'version_done': version_done,
        'version_pending': len(version_leaves) - version_done,
        'percent': int(round(done * 100.0 / total)) if total else 0,
        'by_demand': by_demand,
        'pending_approval': sum(1 for t in active if (t.get('approval_status') or '已通过') == '待审批'),
        'demand_pending_approval': sum(1 for t in demand_leaves
                                       if (t.get('approval_status') or '已通过') == '待审批'),
    }


def test_batches_of_version(version_no, product_code=''):
    try:
        con = get_plugin_db('dept_testing')
        rows = con.execute(
            'SELECT id, batch_no, name, version_no, product_code, status, total, passed, failed, '
            'blocked, conclusion, created_at, completed_at, round_id, campaign_id '
            'FROM dt_batches WHERE (version_no=? OR version_no LIKE ?) '
            'AND COALESCE(product_code,"")=? '
            'AND COALESCE(status,"")<>"已作废" ORDER BY id DESC',
            (version_no or '', (version_no or '') + '-%', product_code or '')).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


def test_transfer_status(batch):
    """取该测试批次对应转测单的确认状态，用于版本页显示“待研发确认/待接测”。"""
    if not batch:
        return ''
    try:
        con = get_plugin_db('dept_testing')
        row = con.execute('SELECT confirm_status FROM qt_transfers WHERE round_id=? ORDER BY id DESC LIMIT 1',
                          (int(batch.get('round_id') or 0),)).fetchone()
        return (row['confirm_status'] or '') if row else ''
    except Exception:
        return ''


def version_snapshot(version_no, product_code=''):
    """版本详情总控台用的四段快照。只读，不改数据。"""
    demands = demands_of_version(version_no, product_code)
    # 已关闭需求仍属于本版范围，只是不再参与推进；统计不能把它们抹成 0，
    # 否则版本页会显示“需求范围 0 条”，而下方清单明明有 1 条已关闭需求。
    demands_all = demands_of_version(version_no, product_code, include_closed=True)
    regression_only = False
    regression_reason = ''
    version_meta = {}
    try:
        vcon = get_plugin_db('version_plan')
        vrow = vcon.execute('SELECT * FROM version_plan_versions '
                            'WHERE version_no=? AND COALESCE(product_code,"")=?',
                            (version_no, product_code or '')).fetchone()
        if vrow:
            version_meta = dict(vrow)
            regression_only = bool(int(version_meta.get('regression_only') or 0))
            regression_reason = version_meta.get('regression_reason') or ''
    except Exception:
        version_meta = {}
    wbs = wbs_summary([d['no'] for d in demands], version_no, product_code)
    batches = test_batches_of_version(version_no, product_code)
    done_batches = [b for b in batches if (b.get('status') or '') in ('测试完成', '已完成')]
    accepted = [d for d in demands_all if (d.get('status') or '') in ('验收通过', '已关闭')]
    published = [d for d in demands_all if (d.get('status') or '') in ('已发布', '已关闭')]
    demand_state = {
        'total': len(demands_all),
        'accepted': len(accepted),
        'published': len(published),
        'percent': int(round(len(accepted) * 100.0 / len(demands_all))) if demands_all else 0,
    }
    no_wbs = [d['no'] for d in demands
              if not ((wbs['by_demand'].get(d['no']) or {}).get('total', 0)
                      or (wbs['by_demand'].get(d['no']) or {}).get('cancelled', 0))]
    unfinished = []
    for d in demands:
        s = wbs['by_demand'].get(d['no']) or {}
        if s.get('pending', 0):
            unfinished.append({'no': d['no'], 'title': d['title'], 'pending': s.get('pending', 0),
                               'owners': s.get('owners') or []})
    # v17.8.22：dt_batches.total 是「转测需求条目数」，不是用例数；原来直接拿它当
    # 用例总数，才会出现「用例执行 1/1」这种看着像只跑了一条用例的误导。
    # 这里按批次绑定的测试轮次，到 qt_iter_cases / qt_executions 里数真实用例。
    case_total, case_executed = 0, 0
    rids = [int(b.get('round_id') or 0) for b in batches if b.get('round_id')]
    counted = False
    if rids:
        try:
            qcon = get_plugin_db('dept_testing')
            ph = ','.join(['?'] * len(rids))
            # 按“每个轮次各算一次”统计，而不是跨轮次去重：发布后回归轮即使复用了
            # 主轮同一批用例，也要算作尚未执行，否则会出现“1/2 批次完成、用例执行 3/3、100%”。
            for row in qcon.execute(
                    'SELECT round_id, COUNT(DISTINCT case_id) c FROM qt_iter_cases '
                    'WHERE round_id IN (%s) GROUP BY round_id' % ph, rids).fetchall():
                case_total += int(row['c'] or 0)
            for row in qcon.execute(
                    'SELECT round_id, COUNT(DISTINCT case_id) c FROM qt_executions '
                    'WHERE round_id IN (%s) AND COALESCE(result,"")<>"" GROUP BY round_id' % ph,
                    rids).fetchall():
                case_executed += int(row['c'] or 0)
            counted = bool(case_total)
        except Exception:
            counted = False
    if not counted:
        # 没有轮次数据的老批次：退回按条目数统计，并在页面标成「条目」而不是「用例」
        case_total = sum(int(b.get('total') or 0) for b in batches)
        case_executed = sum(int(b.get('passed') or 0) + int(b.get('failed') or 0)
                            + int(b.get('blocked') or 0) for b in batches)
    # v17.11.7.0：本轮测试结论（只认最新一个已完成轮次）。判「不通过」时版本停在测试中，
    # 不回滚任何东西；要发布只能走「带遗留发布」，由产品负责人在评审页接受风险。
    latest_conclusion = ''
    if rids:
        try:
            row = qcon.execute(
                'SELECT conclusion FROM qt_rounds WHERE id IN (%s) AND COALESCE(status,"")="已完成" '
                'ORDER BY COALESCE(completed_at,"") DESC, id DESC LIMIT 1' % ph, rids).fetchone()
            latest_conclusion = ((row['conclusion'] if row else '') or '').strip()
        except Exception:
            latest_conclusion = ''
    confirm_status = test_transfer_status(batches[0] if batches else None)
    latest_status = (batches[0].get('status') or '') if batches else ''
    test_complete = bool(batches and len(done_batches) == len(batches)
                         and case_total > 0 and case_executed >= case_total)
    # “有测试任务”不等于“已进入测试”。只有测试侧接测、开始执行或已完成，版本才进入测试阶段；
    # 停在待研发确认/待测试接收时仍属于开发收尾，不能因为建了转测单就把版本提前标成测试中。
    test_started = bool(test_complete or confirm_status in ('已接收', '已完成')
                        or latest_status in ('测试中', '执行中', '已完成'))
    test_state = {
        'total': len(batches),
        'done': len(done_batches),
        'percent': int(round(case_executed * 100.0 / case_total)) if case_total else 0,
        'done_percent': int(round(len(done_batches) * 100.0 / len(batches))) if batches else 0,
        'case_total': case_total,
        'case_executed': case_executed,
        'case_unit': '用例' if counted else '转测条目',
        'case_by_round': counted,
        'latest': batches[0] if batches else None,
        'done_batches': done_batches,
        'confirm_status': confirm_status,
        'latest_status': latest_status,
        'started': test_started,
        'test_complete': test_complete,
        'latest_conclusion': latest_conclusion,
    }
    version_status = (version_meta.get('status') or '').strip()
    version_exists = bool(version_meta)
    review_status = (version_meta.get('release_review_status') or '').strip()
    freeze_date = (version_meta.get('freeze_date') or '').strip()
    # 计划冻结日只是计划；范围是否真的冻结，要看产品负责人是否做过冻结动作。
    scope_frozen = bool((version_meta.get('scope_frozen_at') or '').strip())
    # 页面展示的阶段不是数据库里的手工状态，而是由“需求→WBS→测试→评审”的事实推导。
    if version_status == '已归档':
        stage_label, stage_note, next_action = '已归档', '版本流程已结束', '无需操作'
    elif version_status == '已发布':
        stage_label, stage_note, next_action = '已发布', '发布评审已通过', '可归档或导出发布说明'
    elif test_state['total'] and test_state.get('started'):
        if test_state['test_complete']:
            if review_status == '待评审':
                stage_label, stage_note, next_action = '测试完成 · 待产品负责人评审', '测试完成，发布评审已提交', '产品负责人逐项确认需求/缺陷'
            elif review_status == '已驳回':
                stage_label, stage_note, next_action = '评审已驳回 · 待整改后重提', '测试数据已完成，但发布评审被驳回', '整改后重新提交发布评审'
            elif (test_state.get('latest_conclusion') or '') == '不通过':
                # v17.11.7.0：不通过不回滚，版本留在测试中；修完同任务开新一轮复测。
                stage_label, stage_note, next_action = '测试中 · 本轮不通过', '批次与用例已执行完，但本轮结论为不通过（未回滚任何数据）', '修缺陷后在同一测试任务新开一轮复测；确需发布按「带遗留发布」'
            else:
                stage_label, stage_note, next_action = '测试完成 · 待提交发布评审', '测试批次与用例已全部执行', '测试负责人提交发布评审'
        else:
            confirm = test_state.get('confirm_status') or ''
            latest_status = test_state.get('latest_status') or ''
            if confirm == '待测试接收':
                stage_label, stage_note, next_action = '测试中 · 待测试接测', '研发已确认，等待测试负责人接测', '测试负责人核对并接测'
            elif confirm == '待研发确认' or latest_status in ('待测试', '准备中'):
                stage_label, stage_note, next_action = '测试中 · 待研发确认', '测试任务已创建，尚未进入执行', '研发完成转测会签'
            elif latest_status in ('测试中', '执行中'):
                stage_label, stage_note, next_action = '测试中 · 用例执行中', '测试任务已接测，按批次推进执行', '完成剩余用例并填写结论'
            else:
                stage_label, stage_note, next_action = '测试中 · 待执行', '测试任务已创建，等待开始执行', '按测试范围开始执行用例'
    elif test_state['total']:
        # 转测单已建但还没接测：版本主状态仍是开发中，页面文案必须说“开发收尾/转测确认”，
        # 不能落回 WBS 分支再提示“去发起版本测试”，否则用户会以为任务没建。
        confirm = test_state.get('confirm_status') or ''
        if confirm == '待测试接收':
            stage_label, stage_note, next_action = '开发收尾 · 待测试接测', '研发会签已通过，等待测试负责人接测', '测试负责人核对并接测'
        elif confirm == '待研发确认':
            stage_label, stage_note, next_action = '开发收尾 · 转测待研发确认', '测试任务已创建，等待研发确认人全部同意', '研发完成转测会签'
        else:
            stage_label, stage_note, next_action = '开发收尾 · 转测准备中', '测试任务已创建，尚未进入测试执行', '补齐转测信息并发起研发会签'
    elif wbs['total']:
        # 需求交付任务决定能否转测；版本级交付任务（客户验证包/发布材料）单独展示，不阻塞测试。
        if (wbs['demand_total'] and wbs['demand_pending'] == 0
                and wbs['demand_pending_approval'] == 0) or (not wbs['demand_total'] and wbs['pending'] == 0):
            stage_label, stage_note, next_action = '计划已排且完成 · 待发起测试', '需求 WBS 已完成；版本交付任务 %d/%d，不阻塞测试' % (wbs['version_done'], wbs['version_total']), '产品负责人到部门测试发起版本测试'
        else:
            stage_label, stage_note, next_action = '开发中 · WBS 执行中', '需求 WBS 还有 %d 个执行任务未完成' % wbs['demand_pending'], '研发完成剩余需求 WBS 任务'
    elif regression_only and not demands:
        if scope_frozen:
            stage_label, stage_note, next_action = '纯回归已冻结 · 待发起测试', '纯回归版本没有需求 WBS，可直接发起版本测试', '产品负责人到部门测试发起版本测试'
        elif freeze_date:
            stage_label, stage_note, next_action = '纯回归 · 待冻结范围', '已填计划冻结日，但范围尚未冻结', '确认并冻结需求范围'
        else:
            stage_label, stage_note, next_action = '纯回归 · 待冻结范围', '纯回归版本还没有冻结日', '补齐需求冻结日并冻结范围'
    elif demands or regression_only:
        if scope_frozen:
            stage_label, stage_note, next_action = '需求范围已冻结 · 待排 WBS', '需求范围已由产品负责人确认冻结，WBS 尚未排期', '把本版需求展开为 WBS 交付任务'
        elif freeze_date:
            stage_label, stage_note, next_action = '规划中 · 待冻结需求范围', '已填计划冻结日 %s，范围尚未冻结' % freeze_date, '确认并冻结需求范围'
        else:
            stage_label, stage_note, next_action = '规划中 · 待冻结需求范围', '已有需求，但还没有需求冻结日', '补齐需求冻结日并冻结范围'
    else:
        stage_label, stage_note, next_action = '规划中 · 待纳入需求', '版本还没有需求范围', '从需求工单纳入本版需求'
    scope_ready = ((bool(demands) or regression_only) and not no_wbs and not unfinished
                   and not wbs['demand_pending_approval'])
    transfer_ready = (scope_ready and version_exists
                      and (version_status in ('开发中', '测试中')
                           or (regression_only and not demands and version_status == '已冻结')))
    if not version_exists:
        transfer_blocker = ('版本规划里找不到 %s · %s；请先在产品版本规划里建立该版本'
                            % (product_code or '未指定产品', version_no or '未选择版本'))
    elif version_status in ('已发布', '已归档'):
        transfer_blocker = ('版本当前是「%s」，已进入发布/归档阶段，不能再发起转测；'
                            '如需补测请新建补测版本' % version_status)
    elif version_status == '待发布评审':
        transfer_blocker = ('版本当前是「待发布评审」，测试已完成并进入发布流程，不再发起新转测；'
                            '如需补测请在已有任务内新建补测迭代')
    elif (version_status not in ('开发中', '测试中')
          and not (regression_only and not demands and version_status == '已冻结')):
        transfer_blocker = ('版本当前是「%s」。先把本版需求展开到 WBS，系统会自动进入「开发中」；'
                            '无需手工流转，WBS 完成后再发起转测' % (version_status or '未知'))
    elif not demands and not regression_only:
        transfer_blocker = '版本里还没有需求，先在版本规划里加入需求；纯回归版本请在版本元数据里显式标记'
    elif no_wbs:
        transfer_blocker = '%d 条需求还没有 WBS 交付任务' % len(no_wbs)
    elif wbs['demand_pending_approval']:
        transfer_blocker = '%d 个需求 WBS 执行任务还在待审批' % wbs['demand_pending_approval']
    elif unfinished:
        transfer_blocker = '%d 条需求还有 %d 个 WBS 任务未完成' % (
            len(unfinished), sum(x['pending'] for x in unfinished))
    else:
        transfer_blocker = ''
    return {
        'demands': demands,
        'demand_state': demand_state,
        'wbs': wbs,
        'no_wbs': no_wbs,
        'unfinished': unfinished,
        'test_state': test_state,
        'transfer_ready': transfer_ready,
        'scope_ready': scope_ready,
        'transfer_blocker': transfer_blocker,
        'version_meta': version_meta,
        'version_status': version_status,
        'version_exists': version_exists,
        'regression_only': regression_only,
        'regression_reason': regression_reason,
        'review_status': review_status,
        'stage_label': stage_label,
        'stage_note': stage_note,
        'next_action': next_action,
    }


def version_auto_target(snap):
    """按事实推导版本应在的阶段；不依赖用户点击。"""
    meta = snap.get('version_meta') or {}
    current = (meta.get('status') or '').strip()
    override = (meta.get('status_override') or '').strip()
    if override and override == current:
        return current
    if current in ('已发布', '已归档'):
        return current
    review_status = (meta.get('release_review_status') or '').strip()
    if review_status == '已通过':
        return '已发布'
    test_state = snap.get('test_state') or {}
    if test_state.get('total') and test_state.get('started'):
        if not test_state.get('test_complete'):
            return '测试中'
        # 已经提交、等产品负责人确认时，阶段就是待发布评审；不能因为本轮结论不通过又退回测试中，
        # 否则产品负责人无法确认（评审页只对「待发布评审」开放）。
        if review_status == '待评审':
            return '待发布评审'
        # 评审被驳回后停在测试中，必须由测试负责人整改并重新提交，不能自动再弹回待评审。
        if review_status == '已驳回':
            return '测试中'
        # v17.11.7.0：判「不通过」= 版本留在测试中（批次保留、WBS 不动），
        # 修完在同一测试任务里新开一轮复测；确实要带遗留发布，由测试负责人在版本页提交评审。
        if (test_state.get('latest_conclusion') or '') == '不通过':
            return '测试中'
        return '待发布评审'
    wbs = snap.get('wbs') or {}
    if wbs.get('total'):
        return '开发中'
    # 冻结是产品负责人显式做的范围确认，不能因为“还没有 WBS”被自动降回规划中；
    # 一旦 WBS 任务出现，上面的分支会自然推进到开发中。
    if current == '已冻结':
        return '已冻结'
    meta = snap.get('version_meta') or {}
    # 纯回归版本没有需求 WBS 是正常状态；已在开发/冻结的不要被自动降回规划。
    if meta.get('regression_only') and current in ('开发中', '测试中', '已冻结'):
        return current
    # 只填了计划冻结日不等于已经冻结；冻结是产品负责人在页面底部做的一次范围确认动作。
    # 阶段文案可以提示“需求范围已冻结”，但数据库状态不能因为日期自动跳到已冻结。
    return '规划中'


def reconcile_version_status(version_no, product_code='', operator='系统自动'):
    """把版本主状态与需求/WBS/测试的实际情况对齐。

    只改主状态，不改测试批次、WBS 或发布评审数据；每次变化写版本日志，页面上可以追溯。
    """
    version_no = (version_no or '').strip()
    product_code = (product_code or '').strip()
    if not version_no or not product_code:
        return ''
    snap = version_snapshot(version_no, product_code)
    meta = snap.get('version_meta') or {}
    if not meta:
        return ''
    current = (meta.get('status') or '').strip()
    review_status = (meta.get('release_review_status') or '').strip()
    test_state = snap.get('test_state') or {}
    if review_status == '待评审' and not test_state.get('test_complete'):
        # 测试没完成就提交了发布评审，属于状态倒挂：自动撤回审批，等测试完成后再由测试负责人重提。
        meta['release_review_status'] = '已撤回'
        snap['version_meta'] = meta
        con0 = get_plugin_db('version_plan')
        try:
            con0.execute('UPDATE version_plan_versions SET release_review_status=?, '
                         'release_review_note=COALESCE(release_review_note,"")||?, updated_at=? WHERE id=?',
                         ('已撤回', '\n[%s] 测试未完成，发布评审自动撤回。' % _now(), _now(), int(meta['id'])))
            con0.execute('INSERT INTO version_plan_logs(obj_type, obj_no, action, detail, operator, created_at) '
                         'VALUES (?,?,?,?,?,?)',
                         ('version', version_no, '发布评审核验', '测试未完成，待评审状态倒挂，已自动撤回',
                          operator, _now()))
            con0.commit()
        finally:
            con0.close()
    target = version_auto_target(snap)
    if not target or target == current:
        return current
    con = get_plugin_db('version_plan')
    try:
        con.execute('UPDATE version_plan_versions SET status=?, updated_at=? WHERE id=?',
                    (target, _now(), int(meta['id'])))
        con.execute('INSERT INTO version_plan_logs(obj_type, obj_no, action, detail, operator, created_at) '
                    'VALUES (?,?,?,?,?,?)',
                    ('version', version_no, '状态自动推进',
                     '%s → %s；依据：%s' % (current, target, snap.get('stage_note') or '全链路事实'),
                     operator, _now()))
        con.commit()
    finally:
        con.close()
    return target


def _ensure_campaign(version_no, product_code, operator):
    """一个产品+版本尽量只用一个测试任务；归档的测试任务不复用。"""
    Q = _qt()
    rows = Q.q('SELECT * FROM %s WHERE COALESCE(product_code,"")=? AND COALESCE(target_version,"")=? '
               'AND COALESCE(archived_at,"")="" ORDER BY id DESC'
               % Q.t('qt_campaigns'), (product_code or '', version_no or ''))
    if rows:
        return dict(rows[0]), False
    name = '%s · %s 版本转测' % (product_code or '产品', version_no)
    cid = Q.run('INSERT INTO %s(name, product_code, target_version, owner, description, plan_release_date, '
                'status, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)'
                % Q.t('qt_campaigns'),
                (name, product_code or '', version_no, operator, '由 WBS 版本交付发起转测自动创建',
                 '', 'active', operator, _now(), _now()))
    return dict(Q.one('SELECT * FROM %s WHERE id=?' % Q.t('qt_campaigns'), (cid,))), True


def _ensure_round(cid, version_no, operator, start_date='', end_date='', pure_regression=0, pure_reason=''):
    Q = _qt()
    rows = Q.q('SELECT * FROM %s WHERE campaign_id=? AND COALESCE(version_no,"")=? ORDER BY id DESC'
               % Q.t('qt_rounds'), (cid, version_no or ''))
    if rows:
        r = dict(rows[0])
        if (r.get('status') or '') in ('已完成', '已归档'):
            raise ValueError('该版本在这个测试任务里已经完成过测试；如需补测，请先在部门测试里新建补测迭代')
        # WBS 自动转测常早于产品负责人补周期；用版本规划的提测日/发布日回填，避免接测门禁永远缺“测试周期”。
        changed = False
        if start_date and not (r.get('start_date') or ''):
            r['start_date'] = start_date; changed = True
        if end_date and not (r.get('end_date') or ''):
            r['end_date'] = end_date; changed = True
        if pure_regression and not int(r.get('pure_regression') or 0):
            r['pure_regression'] = 1; changed = True
            if pure_reason:
                r['pure_regression_reason'] = pure_reason
        if changed:
            Q.run('UPDATE %s SET start_date=?, end_date=?, pure_regression=?, pure_regression_reason=?, '
                  'updated_at=? WHERE id=?'
                  % Q.t('qt_rounds'), (r.get('start_date') or '', r.get('end_date') or '',
                                      int(r.get('pure_regression') or 0), r.get('pure_regression_reason') or '',
                                      _now(), int(r['id'])))
        return r, False
    no = (Q.one('SELECT COALESCE(MAX(iteration_no),0)+1 AS n FROM %s WHERE campaign_id=?' % Q.t('qt_rounds'),
                (cid,)) or {}).get('n') or 1
    rid = Q.run('INSERT INTO %s(campaign_id, name, description, iteration_no, version_no, is_release, '
                'start_date, end_date, pure_regression, pure_regression_reason, status, created_by, created_at, updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % Q.t('qt_rounds'),
                (cid, '%s 转测' % version_no, '由 WBS 版本交付发起转测自动创建', no, version_no, 1,
                 start_date or '', end_date or '', int(pure_regression or 0), pure_reason or '',
                 '准备中', operator, _now(), _now()))
    return dict(Q.one('SELECT * FROM %s WHERE id=?' % Q.t('qt_rounds'), (rid,))), True


def _ensure_requirements(cid, demands, operator):
    Q = _qt()
    Q.ensure()
    ids = []
    for d in demands:
        demand_no = (d.get('no') or '').strip()
        if not demand_no:
            continue
        row = Q.one('SELECT * FROM %s WHERE campaign_id=? AND demand_no=? AND deleted_at IS NULL'
                    % Q.t('qt_requirements'), (cid, demand_no))
        req_type = '性能' if '性能' in (d.get('demand_type') or '') else '功能'
        module = (d.get('lead_group') or d.get('dev_group') or d.get('product_code') or '未分模块').strip()
        values = {
            'title': d.get('title') or demand_no,
            'description': d.get('description') or '',
            'priority': d.get('priority') or '',
            'req_type': req_type,
            'source': (d.get('source') or '需求工单').strip(),
            'system_type': '移动通信',
            'module': module,
            'developer': d.get('dev_owner') or '',
            'acceptance': d.get('acceptance') or '',
            'dev_plan': d.get('dev_plan') or '',
            'change_scope': d.get('change_scope') or '',
            'test_scope': d.get('test_scope') or '',
            'qa_test_points': d.get('qa_test_points') or '',
            'self_test_points': d.get('self_test_points') or '',
            'test_plan_snapshot_at': _now(),
            'demand_id': int(d.get('id') or 0),
        }
        if row:
            rid = row['id']
            Q.run('UPDATE %s SET title=?, description=?, priority=?, req_type=?, source=?, system_type=?, '
                  'module=?, developer=?, acceptance=?, dev_plan=?, change_scope=?, test_scope=?, '
                  'qa_test_points=?, self_test_points=?, test_plan_snapshot_at=?, demand_id=?, updated_at=? WHERE id=?'
                  % Q.t('qt_requirements'),
                  (values['title'], values['description'], values['priority'], values['req_type'],
                   values['source'], values['system_type'], values['module'], values['developer'],
                   values['acceptance'], values['dev_plan'], values['change_scope'],
                   values['test_scope'], values['qa_test_points'], values['self_test_points'],
                   values['test_plan_snapshot_at'], values['demand_id'], _now(), rid))
        else:
            code = demand_no
            rid = Q.run('INSERT INTO %s(campaign_id, code, title, description, priority, req_type, source, '
                        'system_type, module, developer, tester, acceptance, dev_plan, change_scope, '
                        'test_scope, qa_test_points, self_test_points, test_plan_snapshot_at, demand_no, '
                        'demand_id, created_at, updated_at) '
                        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % Q.t('qt_requirements'),
                        (cid, code, values['title'], values['description'], values['priority'],
                         values['req_type'], values['source'], values['system_type'], values['module'],
                         values['developer'], '', values['acceptance'], values['dev_plan'],
                         values['change_scope'], values['test_scope'], values['qa_test_points'],
                         values['self_test_points'], values['test_plan_snapshot_at'], demand_no,
                         values['demand_id'], _now(), _now()))
        ids.append(int(rid))
    return ids


def _ensure_bundle(cid, rid, version_no, operator):
    Q = _qt()
    row = Q.one('SELECT * FROM %s WHERE round_id=? AND status="有效" ORDER BY id DESC'
                % Q.t('qt_transfer_bundles'), (rid,))
    if row:
        return dict(row), False
    bid = Q.run('INSERT INTO %s(bundle_no, campaign_id, round_id, version_no, status, external_link, '
                'external_note, note, created_by, created_at) VALUES (?,?,?,?,"有效","","",?,?,?)'
                % Q.t('qt_transfer_bundles'),
                (Q.next_bundle_no(cid), cid, rid, version_no,
                 '由 WBS 版本交付发起转测自动创建；请在部门测试上传被测文件', operator, _now()))
    return dict(Q.one('SELECT * FROM %s WHERE id=?' % Q.t('qt_transfer_bundles'), (bid,))), True


def _ensure_transfer(rid, req_ids, bundle_id, version_no, operator):
    Q = _qt()
    old = Q.transfer_of(rid) or {}
    merged = list(dict.fromkeys([int(x) for x in (json.loads(old.get('new_feature_req_ids') or '[]') if old else [])] + req_ids))
    lines = ['需求工单自动带入，共 %d 条：' % len(merged)]
    reqs = Q.q('SELECT code, title FROM %s WHERE id IN (%s)' % (Q.t('qt_requirements'), ','.join('?' * len(merged))),
               tuple(merged)) if merged else []
    lines += ['- %s %s' % (r['code'], r['title']) for r in reqs[:20]]
    if len(reqs) > 20:
        lines.append('- 其余 %d 条见测试范围' % (len(reqs) - 20))
    if old:
        Q.run('UPDATE %s SET bundle_id=?, software_version=?, new_features=?, new_feature_req_ids=?, updated_by=?, updated_at=? '
              'WHERE round_id=?' % Q.t('qt_transfers'),
              (bundle_id, version_no, '\n'.join(lines), json.dumps(merged), operator, _now(), rid))
    else:
        Q.run('INSERT INTO %s(round_id, bundle_id, software_version, hw_sn, download_url, product_manager, test_manager, '
              'new_features, new_feature_req_ids, regression_defects, regression_defect_nos, basic_features, '
              'basic_feature_req_ids, focus_points, sections_json, confirm_status, updated_by, updated_at) '
              'VALUES (?,?,?,"","","","",?,?,"","","","","","",?,?,?)' % Q.t('qt_transfers'),
              (rid, bundle_id, version_no, '\n'.join(lines), json.dumps(merged), '待研发确认', operator, _now()))
    return merged


def _bind_round_requirements(rid, req_ids):
    Q = _qt()
    for rid_req in req_ids:
        exists = Q.one('SELECT id FROM %s WHERE round_id=? AND requirement_id=?' % Q.t('qt_iter_reqs'),
                       (rid, rid_req))
        if not exists:
            Q.run('INSERT INTO %s(round_id, requirement_id, covered, updated_at) VALUES (?,?,0,?)'
                  % Q.t('qt_iter_reqs'), (rid, rid_req, _now()))


def _qt():
    from plugins.dept_testing import qt_db as Q
    return Q


def create_version_transfer(version_no, product_code, operator, confirm=False):
    """WBS 发起版本转测。返回 dict；confirm=False 只做门禁和预览，不落库。"""
    version_no = (version_no or '').strip()
    product_code = (product_code or '').strip()
    if not version_no:
        raise ValueError('请选择要转测的版本')
    snap = version_snapshot(version_no, product_code)
    if not snap['transfer_ready']:
        raise ValueError(snap['transfer_blocker'] or '版本还不满足转测条件')
    vcon = get_plugin_db('version_plan')
    try:
        v = vcon.execute('SELECT * FROM version_plan_versions WHERE version_no=? AND COALESCE(product_code,"")=?',
                         (version_no, product_code)).fetchone()
    except Exception:
        v = None
    if v is None:
        raise ValueError('版本规划里找不到 %s · %s' % (product_code or '未指定产品', version_no))
    v = dict(v)
    if (v.get('status') or '') not in ('开发中', '测试中'):
        raise ValueError('版本当前是「%s」。先把本版需求展开到 WBS，系统会自动进入「开发中」，无需手工流转' % (v.get('status') or '未知'))
    if not confirm:
        return {'preview': True, 'snapshot': snap, 'version': v}

    Q = _qt()
    campaign, created_campaign = _ensure_campaign(version_no, product_code, operator)
    test_start = (v.get('test_date') or '').strip()
    test_end = (v.get('release_date') or '').strip()
    if test_start and test_end and test_end < test_start:
        test_end = ''
    rid_row, created_round = _ensure_round(campaign['id'], version_no, operator, test_start, test_end,
                                           1 if v.get('regression_only') else 0,
                                           v.get('regression_reason') or '')
    req_ids = _ensure_requirements(campaign['id'], snap['demands'], operator)
    if not req_ids and not int(v.get('regression_only') or 0):
        raise ValueError('没有把任何需求带入部门测试')
    # 需求工单测试方案里录入的用例，转测时复制成该版本测试任务的快照。
    # 这是跨插件同步而不是二次录入：部门测试直接拿到同一批用例。
    try:
        from test_design import copy_to_campaign
        for demand, req_id in zip(snap['demands'], req_ids):
            copy_to_campaign(demand, campaign['id'], req_id, operator)
            # v17.8.10.0：方案里的定制用例复制到测试任务后，必须同时挂进本轮范围。
            # 否则转测单自动带了用例，执行页却“范围 0 条”，完成迭代也会被拦住。
            for case in Q.q('SELECT id FROM %s WHERE campaign_id=? AND requirement_id=? AND deleted_at IS NULL'
                            % Q.t('qt_cases'), (campaign['id'], req_id)):
                if not Q.one('SELECT 1 FROM %s WHERE round_id=? AND case_id=?' % Q.t('qt_iter_cases'),
                              (rid_row['id'], case['id'])):
                    Q.run('INSERT INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
                          % Q.t('qt_iter_cases'), (rid_row['id'], case['id'], _now()))
    except Exception as exc:
        raise ValueError('测试用例同步到部门测试失败：%s' % exc)
    # 纯回归版本没有需求，测试方案里也没有可复制的需求用例；默认带入该产品的基础回归套件，
    # 否则接测门禁会因“用例 0 条”卡死，纯回归永远接不了测。
    if int(v.get('regression_only') or 0) and not req_ids:
        try:
            for case in Q.q('SELECT id FROM %s WHERE COALESCE(product_code,"")=? AND case_kind="baseline" '
                            'AND COALESCE(status,"active")="active" AND deleted_at IS NULL ORDER BY id'
                            % Q.t('qt_cases'), (product_code or '',)):
                if not Q.one('SELECT 1 FROM %s WHERE round_id=? AND case_id=?' % Q.t('qt_iter_cases'),
                              (rid_row['id'], case['id'])):
                    Q.run('INSERT INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
                          % Q.t('qt_iter_cases'), (rid_row['id'], case['id'], _now()))
        except Exception as exc:
            raise ValueError('纯回归基础用例带入失败：%s' % exc)
    bundle, created_bundle = _ensure_bundle(campaign['id'], rid_row['id'], version_no, operator)
    merged = _ensure_transfer(rid_row['id'], req_ids, bundle['id'], version_no, operator)
    _bind_round_requirements(rid_row['id'], merged)
    Q.sync_round(rid_row['id'])

    batch = Q.one('SELECT * FROM %s WHERE round_id=? ORDER BY id DESC' % Q.t('dt_batches'),
                  (rid_row['id'],))
    status_changed = False
    # v17.8.9.0：提交转测只生成转测单，不直接把版本改成「测试中」。
    # 版本状态在测试负责人接测确认后由部门测试写回，保证「未接测不放行」。
    try:
        vcon.execute('INSERT INTO version_plan_logs(obj_type, obj_no, action, detail, operator, created_at) '
                     'VALUES (?,?,?,?,?,?)',
                     ('version', version_no, '提交版本转测',
                      '已生成转测单，等待研发确认与测试接测：%s / 批次 %s'
                      % (campaign['name'], (batch or {}).get('batch_no') or ''),
                      operator, _now()))
    except Exception:
        pass
    vcon.commit()
    return {
        'preview': False,
        'snapshot': snap,
        'campaign': campaign,
        'round': dict(Q.one('SELECT * FROM %s WHERE id=?' % Q.t('qt_rounds'), (rid_row['id'],))),
        'bundle': bundle,
        'batch': dict(batch) if batch else None,
        'created_campaign': created_campaign,
        'created_round': created_round,
        'created_bundle': created_bundle,
        'status_changed': status_changed,
    }
