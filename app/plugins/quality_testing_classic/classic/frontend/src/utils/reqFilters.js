// 需求分析筛选的纯函数：从需求×测试点联表行中提取可选项、按条件过滤
// 独立成模块便于单元测试（tests/unit/frontend/reqFilters.test.js）

/** 提取某字段的可选项：去重、忽略空值 */
export function reqFilterOptions(rows, field) {
  return [...new Set(rows.map(r => r[field]).filter(Boolean))]
}

/** 联动可选项：选中需求类别后仅保留该类别下需求的字段取值 */
export function reqSourceOptions(rows, field, source = '') {
  return reqFilterOptions(
    source ? rows.filter(r => r.req_source === source) : rows, field)
}

/**
 * 按需求类别、体制类型、需求标题、优先级、需求类型、所属模块、研发人员、测试人员过滤，
 * 条件为空表示不限，多个条件同时满足（AND）
 */
export function filterReqPoints(rows, filters = {}) {
  const source = filters.source || ''
  const systemType = filters.system_type || ''
  const keyword = (filters.keyword || '').trim().toLowerCase()
  const priority = filters.priority || ''
  const reqType = filters.req_type || ''
  const module = filters.module || ''
  const developer = filters.developer || ''
  const tester = filters.tester || ''
  return rows.filter(r => (
    (!source || r.req_source === source) &&
    (!systemType || r.system_type === systemType) &&
    (!keyword || (r.req_title || '').toLowerCase().includes(keyword)) &&
    (!priority || r.req_priority === priority) &&
    (!reqType || r.req_type === reqType) &&
    (!module || r.req_module === module) &&
    (!developer || r.developer === developer) &&
    (!tester || r.tester === tester)
  ))
}
