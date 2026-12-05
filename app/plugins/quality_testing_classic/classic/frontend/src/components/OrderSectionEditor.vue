<!-- 转测单内容区块：按领域分卡片逐条录入（协议栈 / 物理层 / 平台） -->
<template>
  <div class="domain-grid">
    <section v-for="domain in visibleDomains" :key="domain.name"
             class="domain-card" :class="`tone-${domain.tone}`">
      <header class="domain-head" @click="toggleCollapse(domain.name)">
        <span class="arrow" :class="{ collapsed: isCollapsed(domain.name) }">›</span>
        <span class="dot" />
        <span class="name">{{ domain.name }}</span>
        <span class="count">{{ items(domain.name).length }}</span>
        <el-button v-if="!disabled" link type="primary" size="small" class="add"
                   @click.stop="addItem(domain.name)">＋ 添加条目</el-button>
      </header>
      <div v-show="!isCollapsed(domain.name)">
        <p v-if="domain.name === UNGROUPED" class="legacy-tip">
          改造前的历史内容，可逐条复制到对应领域后删除
        </p>

        <div v-if="items(domain.name).length" class="item-list">
          <div v-for="(item, index) in items(domain.name)" :key="index" class="item-row">
            <span class="idx">{{ index + 1 }}</span>
            <el-input v-if="!disabled" :ref="el => setInputRef(domain.name, index, el)"
                      :model-value="item" type="textarea" :autosize="{ minRows: 1, maxRows: 3 }"
                      :placeholder="placeholder"
                      @update:model-value="value => setItem(domain.name, index, value)"
                      @keydown.enter.exact.prevent="addItem(domain.name, index)" />
            <div v-else class="ro-text">{{ item }}</div>
            <el-button v-if="!disabled" link type="danger" size="small" class="del"
                       @click.stop="removeItem(domain.name, index)">删除</el-button>
          </div>
        </div>
        <p v-else class="item-empty">暂无条目</p>
      </div>
    </section>
  </div>
</template>

<script setup>
import { computed, reactive, nextTick } from 'vue'
import { ORDER_DOMAINS, UNGROUPED } from '../utils/orderSections'

const DOMAIN_TONES = {
  协议栈: 'blue', 物理层: 'green', 平台: 'orange', [UNGROUPED]: 'gray',
}

const props = defineProps({
  modelValue: { type: Object, required: true },
  disabled: { type: Boolean, default: false },
  placeholder: { type: String, default: '填写一条内容，Enter 新增下一条' },
})
const emit = defineEmits(['update:modelValue'])

const sections = computed(() => props.modelValue || {})
const items = domain => sections.value[domain] || []

// 折叠状态：key=领域名，value=true 表示收起；默认展开
const collapsed = reactive(Object.fromEntries(
  [...ORDER_DOMAINS, UNGROUPED].map(name => [name, false]),
))
function isCollapsed(domain) { return collapsed[domain] ?? false }
function toggleCollapse(domain) { collapsed[domain] = !isCollapsed(domain) }

// 未分领域仅在存在历史内容时展示
const visibleDomains = computed(() => {
  const list = ORDER_DOMAINS.map(name => ({ name, tone: DOMAIN_TONES[name] }))
  if (items(UNGROUPED).length) {
    list.push({ name: UNGROUPED, tone: DOMAIN_TONES[UNGROUPED] })
  }
  return list
})

// 输入引用，用于新增条目后自动聚焦
const inputRefs = {}
function setInputRef(domain, index, el) {
  if (!inputRefs[domain]) inputRefs[domain] = {}
  if (el) inputRefs[domain][index] = el
  else delete inputRefs[domain][index]
}

function mutate(domain, handler) {
  const next = {}
  Object.keys(sections.value).forEach(key => {
    next[key] = [...(sections.value[key] || [])]
  })
  if (!next[domain]) next[domain] = []
  handler(next[domain])
  emit('update:modelValue', next)
}

function setItem(domain, index, value) {
  mutate(domain, list => { list[index] = value })
}

function addItem(domain, index = -1) {
  const target = index + 1
  mutate(domain, list => list.splice(target, 0, ''))
  nextTick(() => inputRefs[domain]?.[target]?.focus?.())
}

function removeItem(domain, index) {
  mutate(domain, list => list.splice(index, 1))
}
</script>

<style scoped>
.domain-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; width: 100%; }
.domain-card { min-width: 0; border: 1px solid #e4e7ed; border-top-width: 3px; border-radius: 8px;
               background: #fafbfc; padding: 10px 10px 8px; display: flex; flex-direction: column; gap: 6px; }
.domain-card.tone-blue { border-top-color: #409eff; }
.domain-card.tone-green { border-top-color: #67c23a; }
.domain-card.tone-orange { border-top-color: #e6a23c; }
.domain-card.tone-gray { border-top-color: #c0c4cc; background: #f7f8fa; }
.domain-head { display: flex; align-items: center; gap: 6px; cursor: pointer; user-select: none; }
.domain-head .arrow { display: inline-block; width: 14px; color: #909399; font-size: 12px;
                      transform: rotate(90deg); transition: transform .2s ease; flex: none; }
.domain-head .arrow.collapsed { transform: rotate(0deg); }
.domain-head .dot { width: 8px; height: 8px; border-radius: 50%; background: #409eff; flex: none; }
.tone-green .dot { background: #67c23a; }
.tone-orange .dot { background: #e6a23c; }
.tone-gray .dot { background: #c0c4cc; }
.domain-head .name { font-size: 13px; font-weight: 600; color: #303133; }
.domain-head .count { min-width: 18px; height: 18px; padding: 0 5px; border-radius: 9px;
                      background: #eef2f7; color: #606266; font-size: 12px; line-height: 18px; text-align: center; }
.domain-head .add { margin-left: auto; }
.legacy-tip { margin: 0; color: #909399; font-size: 12px; line-height: 1.5; }
.item-list { display: flex; flex-direction: column; gap: 6px; }
.item-row { display: flex; align-items: flex-start; gap: 6px; }
.item-row .idx { width: 18px; height: 18px; margin-top: 4px; border-radius: 50%; flex: none;
                 background: #fff; border: 1px solid #dcdfe6; color: #909399;
                 font-size: 12px; line-height: 16px; text-align: center; }
.item-row :deep(.el-textarea__inner) { padding: 4px 8px; font-size: 13px; line-height: 20px; }
.item-row .del { margin-top: 2px; flex: none; }
.item-empty { margin: 0; padding: 6px 0 2px 2px; color: #c0c4cc; font-size: 12px; }
.ro-text { flex: 1; min-width: 0; padding: 3px 0; color: #606266; font-size: 13px;
           white-space: pre-wrap; word-break: break-word; }

@media (max-width: 1200px) {
  .domain-grid { grid-template-columns: 1fr; }
}
</style>
