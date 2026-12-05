// 转测单三个内容区块的领域结构化：文本 <-> 条目互转、需求按模块分组
// 独立成模块便于单元测试（tests/unit/frontend/orderSections.test.js）

export const ORDER_DOMAINS = ['协议栈', '物理层', '平台']
export const UNGROUPED = '未分领域'
export const UNGROUPED_MODULE = '未分模块'

const HEADERS = new Set([...ORDER_DOMAINS, UNGROUPED])
const HEADER_RE = /^【\s*(.+?)\s*】$/
// 行首序号：1. / 1、 / 1) / - / * / •
const NUMBER_RE = /^\s*(?:\d+\s*[.、)]|[-*•])\s*/

/** 空的领域条目集合，保持固定键顺序 */
export function emptySections() {
  return { 协议栈: [], 物理层: [], 平台: [], [UNGROUPED]: [] }
}

/**
 * 解析转测单文本为领域条目。
 * 仅整行精确匹配领域标题；无标题的历史文本归入「未分领域」。
 */
export function parseSections(text) {
  const sections = emptySections()
  if (!text) return sections
  let current = UNGROUPED
  String(text).split(/\r?\n/).forEach(raw => {
    const line = raw.trim()
    if (!line) return
    const matched = line.match(HEADER_RE)
    if (matched && HEADERS.has(matched[1])) {
      current = matched[1]
      return
    }
    const content = line.replace(NUMBER_RE, '').trim()
    if (content) sections[current].push(content)
  })
  return sections
}

/** 序列化为带领域标题与序号的文本；只有未分领域内容时按纯文本行输出，兼容历史数据 */
export function serializeSections(sections) {
  const source = sections || {}
  const pick = domain => (source[domain] || [])
    .map(item => String(item || '').trim())
    .filter(Boolean)

  const parts = []
  ORDER_DOMAINS.forEach(domain => {
    const items = pick(domain)
    if (!items.length) return
    parts.push(`【${domain}】`)
    items.forEach((item, i) => parts.push(`${i + 1}. ${item}`))
  })

  const ungrouped = pick(UNGROUPED)
  if (ungrouped.length) {
    if (!parts.length) return ungrouped.join('\n')
    parts.push(`【${UNGROUPED}】`)
    ungrouped.forEach((item, i) => parts.push(`${i + 1}. ${item}`))
  }
  return parts.join('\n')
}

/** 需求按所属模块分组：领域顺序优先，其余模块按名称排序，空模块归「未分模块」 */
export function groupByModule(requirements = []) {
  const groups = new Map()
  requirements.forEach(req => {
    const module = String(req.module || '').trim() || UNGROUPED_MODULE
    if (!groups.has(module)) groups.set(module, [])
    groups.get(module).push(req)
  })
  return [...groups.entries()]
    .map(([module, options]) => ({ module, options }))
    .sort((a, b) => moduleRank(a.module) - moduleRank(b.module) ||
      a.module.localeCompare(b.module, 'zh'))
}

function moduleRank(module) {
  const index = ORDER_DOMAINS.indexOf(module)
  if (index >= 0) return index
  return module === UNGROUPED_MODULE ? ORDER_DOMAINS.length : ORDER_DOMAINS.length + 1
}
