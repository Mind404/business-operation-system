// 需求 / 测试点 / 追溯矩阵的展开收起纯函数：
// 独立成模块便于单元测试（tests/unit/frontend/expandRows.test.js）

/** 切换集合中的某个 ID，返回新集合（不修改原集合） */
export function toggleId(ids, id) {
  const next = new Set(ids)
  next.has(id) ? next.delete(id) : next.add(id)
  return next
}

/** 提取行中某字段的全部非空 ID（去重、保持出现顺序） */
export function uniqueIds(rows, key = 'reqId') {
  const out = []
  const seen = new Set()
  for (const row of rows) {
    const value = row[key]
    if (value === null || value === undefined || seen.has(value)) continue
    seen.add(value)
    out.push(value)
  }
  return out
}

/**
 * 测试范围表格：需求 × 测试点联表
 * 展开：每个测试点一行；收起：每个需求仅保留首行并标注测试点数量
 */
export function buildScopeRows(requirements, points, expandedIds = new Set()) {
  const rows = []
  for (const req of requirements || []) {
    if (!req.in_scope) continue
    const base = {
      reqId: req.id, req,
      code: req.code, title: req.title,
      description: req.description, acceptance: req.acceptance,
      priority: req.priority, req_type: req.req_type, source: req.source,
      system_type: req.system_type,
      module: req.module, developer: req.developer, tester: req.tester,
    }
    const pts = (points || []).filter(p => p.requirement_id === req.id)
    const group = pts.length
      ? pts.map(p => ({
        ...base, point_code: p.code, point_title: p.title, point_cases: p.case_count,
      }))
      : [{ ...base, point_code: '', point_title: '', point_cases: '' }]
    if (expandedIds.has(req.id)) {
      group.forEach((row, i) => rows.push({ ...row, __req_first: i === 0 }))
    } else {
      rows.push({
        ...group[0],
        point_code: '', point_title: '', point_cases: '',
        __collapsed: true, __point_count: pts.length, __req_first: true,
      })
    }
  }
  return rows
}

/**
 * 需求分析表格：需求 × 测试点联表行（需求字段在每行重复）
 * 展开：展示该需求全部测试点行；收起：仅保留需求信息与测试点数量
 */
export function buildReqPointRows(rows, expandedIds = new Set()) {
  const groups = new Map()
  for (const row of rows || []) {
    if (!groups.has(row.req_id)) groups.set(row.req_id, [])
    groups.get(row.req_id).push(row)
  }
  const out = []
  groups.forEach(list => {
    if (expandedIds.has(list[0].req_id)) {
      out.push(...list)
    } else {
      out.push({
        ...list[0],
        point_id: null, point_code: '', point_title: '', design_method: '',
        __collapsed: true,
        __point_count: list.filter(x => x.point_id).length,
      })
    }
  })
  return out
}

/**
 * 追溯矩阵：需求 → 测试点 → 用例 三层行
 * 默认全部展开；被收起的需求只保留需求行
 */
export function buildTraceRows(trace, collapsedIds = new Set()) {
  const rows = []
  for (const r of trace || []) {
    rows.push({
      key: 'r' + r.id, depth: 0, reqId: r.id, type: '需求', tagType: 'primary',
      code: r.code || '无编号', title: r.title, priority: r.priority,
      developer: r.developer, tester: r.tester,
    })
    if (collapsedIds.has(r.id)) continue
    for (const p of r.points || []) {
      rows.push({
        key: 'p' + p.id, depth: 1, type: '测试点', tagType: 'success',
        code: p.code || '无编号', title: p.title, priority: '',
      })
      for (const c of p.cases || []) {
        rows.push({
          key: 'c' + c.id, depth: 2, type: '用例', tagType: 'info',
          code: c.code || '无编号', title: c.title, priority: c.priority,
        })
      }
    }
  }
  return rows
}
