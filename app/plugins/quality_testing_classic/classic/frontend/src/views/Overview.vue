<!-- 质量总览：任务维度 KPI，需求/测试点/用例库分类统计 -->
<template>
  <div class="page-stack" v-loading="loading">
    <div class="page-card">
      <div class="page-head">
        <div>
          <h3 class="page-title">质量总览</h3>
          <p class="page-sub">数据来源：任务级需求/测试点/用例库，以及各迭代的执行结果</p>
        </div>
        <div class="page-actions">
          <el-select v-model="campaignId" placeholder="全部转测任务" clearable style="width: 280px" @change="loadAll">
            <el-option v-for="c in campaigns" :key="c.id" :value="c.id"
                       :label="`${c.name}${c.status === 'archived' ? '（已归档）' : ''}`" />
          </el-select>
          <el-button @click="loadAll">刷新</el-button>
        </div>
      </div>
    </div>

    <div class="kpi-grid cols-6">
      <div class="page-card kpi"><div class="num">{{ summary.requirement_count || 0 }}</div><div class="lbl">需求总数</div></div>
      <div class="page-card kpi"><div class="num">{{ summary.test_point_count || 0 }}</div><div class="lbl">测试点</div></div>
      <div class="page-card kpi"><div class="num">{{ summary.case_design_total || 0 }}</div><div class="lbl">用例设计</div></div>
      <div class="page-card kpi"><div class="num">{{ summary.execution_total || 0 }}</div><div class="lbl">执行记录</div></div>
      <div class="page-card kpi"><div class="num pass">{{ summary.pass_rate || 0 }}%</div><div class="lbl">总通过率</div></div>
      <div class="page-card kpi"><div class="num fail">{{ summary.bug_total || 0 }}</div><div class="lbl">发现缺陷</div></div>
    </div>

    <div class="chart-grid">
      <div class="page-card">
        <div class="section-head"><h4 class="section-title">需求统计</h4><span class="hint">按需求类型分类</span></div>
        <div ref="reqTypeChart" class="chart" />
        <el-empty v-if="!byReqType.length" :image-size="50" description="暂无数据" />
      </div>
      <div class="page-card">
        <div class="section-head"><h4 class="section-title">需求统计</h4><span class="hint">按所属模块分类</span></div>
        <div ref="reqModuleChart" class="chart" />
        <el-empty v-if="!byReqModule.length" :image-size="50" description="暂无数据" />
      </div>
      <div class="page-card">
        <div class="section-head"><h4 class="section-title">测试点统计</h4><span class="hint">按测试方法分类</span></div>
        <div ref="pointMethodChart" class="chart" />
        <el-empty v-if="!byPointMethod.length" :image-size="50" description="暂无数据" />
      </div>
      <div class="page-card">
        <div class="section-head"><h4 class="section-title">用例统计</h4><span class="hint">按用例类型分类</span></div>
        <div ref="caseTypeChart" class="chart" />
        <el-empty v-if="!byCaseType.length" :image-size="50" description="暂无数据" />
      </div>
      <div class="page-card">
        <div class="section-head"><h4 class="section-title">用例统计</h4><span class="hint">按测试环境分类</span></div>
        <div ref="caseEnvChart" class="chart" />
        <el-empty v-if="!byCaseEnv.length" :image-size="50" description="暂无数据" />
      </div>
    </div>

    <div class="page-card">
      <div class="section-head">
        <div>
          <h4 class="section-title">任务通过率</h4>
          <p class="section-desc">按执行记录计算的通过率，点击行进入任务工作台</p>
        </div>
      </div>
      <el-table :data="campaigns" stripe>
        <el-table-column prop="name" label="转测任务" min-width="200">
          <template #default="{ row }">
            <span class="strong">{{ row.name }}</span>
            <el-tag v-if="row.status === 'archived'" size="small" type="info" class="ml">已归档</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="target_version" label="目标版本" width="120" />
        <el-table-column prop="current_version" label="当前迭代" width="120" />
        <el-table-column label="迭代进度" width="200">
          <template #default="{ row }">
            <div class="track"><div class="fill" :style="{ width: progress(row) + '%' }" /></div>
            <span class="muted">{{ row.iterations_done }}/{{ row.iterations_total }} 完成</span>
          </template>
        </el-table-column>
        <el-table-column label="转测周期" width="220">
          <template #default="{ row }">
            <span v-if="row.period_start && row.period_end">{{ row.period_start }} ~ {{ row.period_end }}</span>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="耗时" width="90" align="center">
          <template #default="{ row }">
            <span v-if="row.duration_days != null">{{ row.duration_days }} 天</span>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column prop="requirement_count" label="需求" width="80" align="center" />
        <el-table-column prop="case_total" label="用例" width="80" align="center" />
        <el-table-column prop="execution_total" label="执行" width="80" align="center" />
        <el-table-column label="通过率" width="150">
          <template #default="{ row }">
            <div class="rate" v-if="row.execution_total">
              <div class="track small"><div class="fill" :style="{ width: row.pass_rate + '%', background: rateColor(row.pass_rate) }" /></div>
              <span :style="{ color: rateColor(row.pass_rate) }">{{ row.pass_rate }}%</span>
            </div>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="90">
          <template #default="{ row }">
            <el-button link type="primary" @click="$router.push(`/versions/${row.id}`)">进入</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted, onBeforeUnmount, nextTick, watch } from 'vue'
import * as echarts from 'echarts'
import api from '../api'

const loading = ref(false)
const campaigns = ref([])
const campaignId = ref('')
const summary = ref({})
const byReqType = ref([])
const byReqModule = ref([])
const byPointMethod = ref([])
const byCaseType = ref([])
const byCaseEnv = ref([])

const reqTypeChart = ref(null)
const reqModuleChart = ref(null)
const pointMethodChart = ref(null)
const caseTypeChart = ref(null)
const caseEnvChart = ref(null)
const charts = {}

function progress(row) {
  return row.iterations_total ? Math.round(row.iterations_done / row.iterations_total * 100) : 0
}
function rateColor(rate) {
  return rate >= 95 ? '#67c23a' : rate >= 90 ? '#e6a23c' : '#f56c6c'
}

function renderPie(el, key, data, seriesName) {
  if (!el) return
  if (!charts[key]) charts[key] = echarts.init(el)
  if (!data.length) { charts[key].clear(); return }
  charts[key].setOption({
    tooltip: {
      trigger: 'item',
      formatter: (p) => `${p.name}<br/>数量 ${p.value} 条（${p.percent}%）`,
    },
    legend: { bottom: 0, icon: 'circle', itemWidth: 8, itemHeight: 8, textStyle: { fontSize: 11 } },
    series: [{
      name: seriesName, type: 'pie', radius: ['42%', '66%'], center: ['50%', '44%'],
      label: { formatter: '{b}\n{d}%', fontSize: 11 },
      data: data.map(d => ({ name: d.name, value: d.total })),
    }],
  }, true)
}

function loadCharts() {
  nextTick(() => {
    renderPie(reqTypeChart.value, 'reqType', byReqType.value, '需求类型')
    renderPie(reqModuleChart.value, 'reqModule', byReqModule.value, '所属模块')
    renderPie(pointMethodChart.value, 'pointMethod', byPointMethod.value, '测试方法')
    renderPie(caseTypeChart.value, 'caseType', byCaseType.value, '用例类型')
    renderPie(caseEnvChart.value, 'caseEnv', byCaseEnv.value, '测试环境')
  })
}

async function loadAll() {
  loading.value = true
  try {
    const params = campaignId.value ? { campaign_id: campaignId.value } : {}
    const [campaignList, sum, req, module, point, kase, env] = await Promise.all([
      api.get('/api/campaigns'),
      api.get('/api/analytics/summary', { params }),
      api.get('/api/analytics/by-req-type', { params }),
      api.get('/api/analytics/by-req-module', { params }),
      api.get('/api/analytics/by-point-method', { params }),
      api.get('/api/analytics/by-case-type', { params }),
      api.get('/api/analytics/by-case-env', { params }),
    ])
    campaigns.value = campaignList
    summary.value = sum
    byReqType.value = req
    byReqModule.value = module
    byPointMethod.value = point
    byCaseType.value = kase
    byCaseEnv.value = env
    loadCharts()
  } finally { loading.value = false }
}

function onResize() {
  Object.values(charts).forEach(c => c && c.resize())
}

onMounted(async () => {
  await loadAll()
  window.addEventListener('resize', onResize)
})

watch([byReqType, byReqModule, byPointMethod, byCaseType, byCaseEnv], loadCharts)

onBeforeUnmount(() => {
  window.removeEventListener('resize', onResize)
  Object.values(charts).forEach(c => c && c.dispose())
})
</script>

<style scoped>
.kpi { text-align: center; padding: 16px 8px; border-top: 3px solid #409eff; }
.kpi:nth-child(2) { border-color: #409eff; }
.kpi:nth-child(3) { border-color: #e6a23c; }
.kpi:nth-child(4) { border-color: #67c23a; }
.kpi:nth-child(5) { border-color: #f56c6c; }
.kpi:nth-child(6) { border-color: #909399; }
.num.pass { color: #67c23a; }
.num.fail { color: #f56c6c; }
.chart-grid { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 14px; }
.chart-grid > .page-card { min-width: 0; }
.chart { height: 240px; }
.hint { color: #909399; font-size: 12px; }
.strong { font-weight: 600; }
.ml { margin-left: 6px; }
.muted { color: #909399; }
.track { height: 6px; background: #ebeef5; border-radius: 3px; overflow: hidden; margin-bottom: 4px; }
.track.small { width: 66px; display: inline-block; margin: 0 6px 0 0; vertical-align: middle; }
.fill { height: 100%; background: #67c23a; border-radius: 3px; }
.rate { display: flex; align-items: center; font-size: 12px; }
</style>
