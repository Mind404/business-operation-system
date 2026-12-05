<!-- 版本转测：以「转测任务」为入口，任务下包含多个迭代版本，最终发布并归档 -->
<template>
  <div class="page-stack">
    <div class="page-card">
      <div class="page-head">
        <div>
          <h3 class="page-title">版本转测</h3>
          <p class="page-sub">项目经理发起本轮转测任务，任务覆盖多个迭代版本，每个迭代负责不同的需求项，最终发布最后一个迭代并归档</p>
        </div>
        <div class="page-actions">
          <el-button v-if="userStore.role !== 'guest'" type="primary" @click="openCreate">新建转测任务</el-button>
        </div>
      </div>
    </div>

    <div class="kpi-grid cols-4">
      <div class="page-card kpi" v-for="s in stats" :key="s.label">
        <div class="num">{{ s.value }}</div>
        <div class="lbl">{{ s.label }}</div>
      </div>
    </div>

    <div class="page-card">
      <div class="toolbar">
        <el-radio-group v-model="statusFilter">
          <el-radio-button v-for="s in statusOptions" :key="s.value" :value="s.value">{{ s.label }}</el-radio-button>
        </el-radio-group>
        <div class="spacer" />
        <el-select v-model="ownerFilter" clearable placeholder="全部负责人" style="width: 130px">
          <el-option v-for="o in owners" :key="o" :label="o" :value="o" />
        </el-select>
        <el-input v-model="keyword" clearable placeholder="搜索任务名称 / 目标版本" style="width: 220px" />
      </div>

      <el-table :data="filtered" v-loading="loading" stripe>
        <el-table-column label="任务名称" min-width="200">
          <template #default="{ row }">
            <div class="task-name">{{ row.name }}</div>
            <div class="task-sub">{{ row.status === 'archived' ? '已发布 · 只读归档' : `发起于 ${row.created_at.slice(0, 10)}` }}</div>
          </template>
        </el-table-column>
        <el-table-column label="目标发布版本" width="120">
          <template #default="{ row }">{{ row.target_version || '—' }}</template>
        </el-table-column>
        <el-table-column label="迭代进度" width="140">
          <template #default="{ row }">
            <span class="dots">
              <span v-for="i in row.iterations_total" :key="i" class="dot" :class="{ done: i <= row.iterations_done }" />
            </span>
            <span class="progress-text">{{ row.iterations_done }}/{{ row.iterations_total }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="requirement_count" label="需求项" width="82" />
        <el-table-column prop="test_point_count" label="测试点" width="82" />
        <el-table-column prop="case_total" label="用例库" width="82" />
        <el-table-column prop="execution_total" label="执行" width="78" />
        <el-table-column label="执行率" width="110">
          <template #default="{ row }">
            <div class="rate" v-if="row.scope_case_count">
              <span class="val" :style="{ color: rateColor(execRate(row)) }">{{ execRate(row) }}%</span>
            </div>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="通过率" width="130">
          <template #default="{ row }">
            <div class="rate" v-if="row.execution_total">
              <div class="track"><div class="fill" :style="{ width: row.pass_rate + '%', background: rateColor(row.pass_rate) }" /></div>
              <span class="val" :style="{ color: rateColor(row.pass_rate) }">{{ row.pass_rate }}%</span>
            </div>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="负责人" width="90">
          <template #default="{ row }">{{ row.owner || '—' }}</template>
        </el-table-column>
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="taskStatus(row).type" size="small">{{ taskStatus(row).text }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="计划发布" width="110">
          <template #default="{ row }"><span class="muted">{{ row.plan_release_date || '—' }}</span></template>
        </el-table-column>
        <el-table-column label="操作" width="130" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="$router.push(`/versions/${row.id}`)">进入</el-button>
            <el-popconfirm v-if="row.status !== 'archived'" title="删除该任务及其全部迭代数据？" width="240" @confirm="del(row.id)">
              <template #reference><el-button link type="danger">删除</el-button></template>
            </el-popconfirm>
          </template>
        </el-table-column>
      </el-table>
      <div class="table-foot">共 {{ filtered.length }} 个转测任务 · 已归档任务保留全部历史数据，只读查看</div>
    </div>

    <el-dialog v-model="dlg" title="新建转测任务" width="640px">
      <el-form label-width="120px">
        <el-form-item label="任务名称" required>
          <el-input v-model="form.name" placeholder="如：V2.1 版本转测" />
        </el-form-item>
        <el-form-item label="目标发布版本">
          <el-input v-model="form.target_version" placeholder="如：V2.1.3" />
        </el-form-item>
        <el-form-item label="计划发布日期">
          <el-date-picker v-model="form.plan_release_date" type="date" value-format="YYYY-MM-DD" style="width: 100%" />
        </el-form-item>
        <el-form-item label="说明">
          <el-input v-model="form.description" type="textarea" :rows="3" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dlg = false">取消</el-button>
        <el-button type="primary" @click="create">创建</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { ElMessage } from 'element-plus'
import api from '../api'
import { userStore } from '../stores/user'

const rows = ref([])
const loading = ref(false)
const dlg = ref(false)
const statusFilter = ref('all')
const ownerFilter = ref('')
const keyword = ref('')
const form = reactive({ name: '', target_version: '', plan_release_date: '', description: '' })

const statusOptions = [
  { value: 'all', label: '全部' },
  { value: 'active', label: '进行中' },
  { value: 'pending', label: '待归档' },
  { value: 'archived', label: '已归档' },
]

function taskStatus(row) {
  if (row.status === 'archived') return { text: '已归档', type: 'info', key: 'archived' }
  if (row.can_archive) return { text: '待归档', type: 'warning', key: 'pending' }
  return { text: '进行中', type: 'primary', key: 'active' }
}

const stats = computed(() => ([
  { label: '进行中任务', value: rows.value.filter(r => r.status !== 'archived').length },
  { label: '待归档任务', value: rows.value.filter(r => r.can_archive).length },
  { label: '迭代总数', value: rows.value.reduce((s, r) => s + r.iterations_total, 0) },
  { label: '已归档任务', value: rows.value.filter(r => r.status === 'archived').length },
]))

const owners = computed(() => [...new Set(rows.value.map(r => r.owner).filter(Boolean))])

const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  return rows.value.filter(r => {
    const st = taskStatus(r).key
    if (statusFilter.value !== 'all' && st !== statusFilter.value) return false
    if (ownerFilter.value && r.owner !== ownerFilter.value) return false
    if (kw && !`${r.name} ${r.target_version} ${r.current_version}`.toLowerCase().includes(kw)) return false
    return true
  })
})

function rateColor(rate) {
  return rate >= 95 ? '#67c23a' : rate >= 90 ? '#e6a23c' : '#f56c6c'
}

// 任务级执行率 = 已执行用例数（跨迭代去重）/ 范围并集内用例数（UNEXECUTED 不计入）
function execRate(row) {
  if (!row || !row.scope_case_count) return 0
  return parseFloat((row.executed_case_count / row.scope_case_count * 100).toFixed(1))
}

function openCreate() {
  Object.assign(form, { name: '', target_version: '', plan_release_date: '', description: '' })
  dlg.value = true
}

async function load() {
  loading.value = true
  try { rows.value = await api.get('/api/campaigns') } finally { loading.value = false }
}

async function create() {
  if (!form.name.trim()) return ElMessage.warning('请输入任务名称')
  await api.post('/api/campaigns', form)
  ElMessage.success('任务创建成功，请新增迭代版本')
  dlg.value = false
  load()
}

async function del(id) {
  await api.delete(`/api/campaigns/${id}`)
  ElMessage.success('已删除')
  load()
}

onMounted(load)
</script>

<style scoped>
.kpi { text-align: center; padding: 16px 8px; border-top: 3px solid #409eff; }
.kpi:nth-child(2) { border-color: #e6a23c; }
.kpi:nth-child(3) { border-color: #67c23a; }
.kpi:nth-child(4) { border-color: #c0c4cc; }
.task-name { font-weight: 600; }
.task-sub { color: #909399; font-size: 12px; margin-top: 4px; }
.dots { display: inline-flex; align-items: center; gap: 5px; }
.dot { width: 8px; height: 8px; border-radius: 50%; background: #dcdfe6; }
.dot.done { background: #67c23a; }
.progress-text { font-size: 12px; color: #909399; margin-left: 6px; }
.rate { display: flex; align-items: center; gap: 8px; }
.track { width: 66px; height: 6px; background: #ebeef5; border-radius: 3px; overflow: hidden; }
.fill { height: 100%; border-radius: 3px; }
.val { font-size: 12px; min-width: 42px; }
</style>
