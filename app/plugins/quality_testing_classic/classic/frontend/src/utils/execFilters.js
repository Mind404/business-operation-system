// 用例执行列表筛选与批量标记载荷的纯函数：
// 独立成模块便于单元测试（tests/unit/frontend/execFilters.test.js）

export const CASE_TYPE_OPTIONS = ['手动', '自动化']
export const TEST_ENV_OPTIONS = ['内场', '外场']

/** 执行列表只展示已选中的用例 */
export function selectedCases(cases) {
  return (cases || []).filter(c => c.selected)
}

/** 关联需求下拉：随需求类别联动 */
export function buildReqFilterOptions(cases, source = '') {
  const map = new Map()
  for (const c of selectedCases(cases)) {
    if (!c.requirement_id) continue
    if (source && (c.requirement_source || '') !== source) continue
    if (!map.has(c.requirement_id)) {
      map.set(c.requirement_id, {
        id: c.requirement_id,
        label: `${c.requirement_code || ''} ${c.requirement_title || ''}`.trim(),
      })
    }
  }
  return [...map.values()]
}

/** 关联测试点下拉：随需求类别、关联需求联动 */
export function buildPointFilterOptions(cases, source = '', requirementId = null) {
  const map = new Map()
  for (const c of selectedCases(cases)) {
    if (!c.test_point_id) continue
    if (source && (c.requirement_source || '') !== source) continue
    if (requirementId && c.requirement_id !== requirementId) continue
    if (!map.has(c.test_point_id)) {
      map.set(c.test_point_id, {
        id: c.test_point_id,
        label: `${c.test_point_code || ''} ${c.test_point_title || ''}`.trim(),
      })
    }
  }
  return [...map.values()]
}

/** 用例类型可选项：固定选项 + 数据中出现的值 */
export function buildCaseTypeOptions(cases, defaults = CASE_TYPE_OPTIONS) {
  const set = new Set(defaults)
  for (const c of selectedCases(cases)) if (c.case_type) set.add(c.case_type)
  return [...set]
}

/** 测试环境可选项：固定选项 + 数据中出现的值 */
export function buildTestEnvOptions(cases, defaults = TEST_ENV_OPTIONS) {
  const set = new Set(defaults)
  for (const c of selectedCases(cases)) if (c.test_env) set.add(c.test_env)
  return [...set]
}

/**
 * 执行列表筛选：用例名称/编号、需求类别、关联需求、关联测试点、
 * 优先级、用例类型、测试环境、测试结果，多个条件同时满足（AND）
 */
export function filterExecCases(cases, filters = {}) {
  let list = selectedCases(cases)
  const keyword = (filters.keyword || '').trim().toLowerCase()
  if (keyword) {
    list = list.filter(c => (c.code || '').toLowerCase().includes(keyword)
      || (c.title || '').toLowerCase().includes(keyword))
  }
  if (filters.source) list = list.filter(c => (c.requirement_source || '') === filters.source)
  if (filters.requirementId) list = list.filter(c => c.requirement_id === filters.requirementId)
  if (filters.pointId) list = list.filter(c => c.test_point_id === filters.pointId)
  if (filters.priority) list = list.filter(c => c.priority === filters.priority)
  if (filters.caseType) list = list.filter(c => (c.case_type || '') === filters.caseType)
  if (filters.testEnv) list = list.filter(c => (c.test_env || '') === filters.testEnv)
  if (filters.result === 'notrun') {
    list = list.filter(c => !c.execution || c.execution.result === 'notrun')
  } else if (filters.result) {
    list = list.filter(c => c.execution && c.execution.result === filters.result)
  }
  return list
}

/**
 * 筛选联动：需求类别变化后，失效的关联需求 / 关联测试点自动清空；
 * 关联需求变化后，失效的关联测试点自动清空
 */
export function reconcileFilters(cases, filters = {}) {
  const source = filters.source || ''
  const reqOptions = buildReqFilterOptions(cases, source)
  const requirementId = filters.requirementId
    && reqOptions.some(r => r.id === filters.requirementId) ? filters.requirementId : null
  const pointOptions = buildPointFilterOptions(cases, source, requirementId)
  const pointId = filters.pointId
    && pointOptions.some(p => p.id === filters.pointId) ? filters.pointId : null
  return { requirementId, pointId }
}

/**
 * 批量标记载荷：仅允许更新执行结果、执行人、备注。
 * 缺陷描述不支持批量编辑，禁止出现在载荷中。
 */
export function buildBulkMarkPayload(caseIds, form = {}) {
  const payload = { case_ids: caseIds || [] }
  if (form.result) payload.result = form.result
  if (form.executor) payload.executor = form.executor
  if (form.remark) payload.remark = form.remark
  return payload
}
