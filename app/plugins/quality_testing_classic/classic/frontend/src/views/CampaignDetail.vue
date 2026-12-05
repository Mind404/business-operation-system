<!-- 转测任务工作台：任务 KPI + 迭代时间轴 + 需求/测试点/用例/追溯 -->
<template>
  <div v-loading="loading">
    <div class="back" @click="$router.push('/versions')">← 返回任务列表</div>

    <div class="page-stack">
      <div class="page-card">
        <div class="page-head">
          <div>
            <h3 class="page-title">
              {{ info.name || '加载中…' }}
              <el-tag :type="statusTag.type" size="small">{{ statusTag.text }}</el-tag>
            </h3>
            <p class="page-sub">
              负责人：{{ info.owner || '—' }}　|　目标发布版本：{{ info.target_version || '—' }}　|　计划发布日期：{{ info.plan_release_date || '—' }}　|　发起时间：{{ (info.created_at || '').slice(0, 10) || '—' }}
            </p>
            <p v-if="info.description" class="page-sub">{{ info.description }}</p>
            <p v-if="info.status === 'archived'" class="ro-tip">
              任务已归档（{{ (info.archived_at || '').slice(0, 10) }}），全部数据只读；如需继续转测请新建任务
            </p>
          </div>
          <div class="page-actions">
            <template v-if="writable">
              <el-button @click="openEdit">编辑任务</el-button>
            </template>
            <template v-if="isAdmin">
              <el-button type="primary" :disabled="!info.can_archive" :title="archiveTip" @click="archive">归档任务</el-button>
            </template>
            <el-button v-if="!writable && !isAdmin" @click="$router.push('/versions')">返回列表</el-button>
          </div>
        </div>
      </div>

      <div class="kpi-grid cols-7">
        <div class="page-card kpi" title="全部迭代测试范围并集内的需求数"><div class="num">{{ info.scope_requirement_count || 0 }}</div><div class="lbl">需求项</div></div>
        <div class="page-card kpi" title="范围并集内需求下的测试点数"><div class="num">{{ info.scope_point_count || 0 }}</div><div class="lbl">测试点</div></div>
        <div class="page-card kpi" title="范围并集内需求的测试点关联的用例数"><div class="num">{{ info.scope_case_count || 0 }}</div><div class="lbl">用例库</div></div>
        <div class="page-card kpi"><div class="num">{{ info.execution_total || 0 }}</div><div class="lbl">执行记录</div></div>
        <div class="page-card kpi" title="已执行用例数（跨迭代去重）/ 范围并集内用例数"><div class="num">{{ execRate }}%</div><div class="lbl">执行率</div></div>
        <div class="page-card kpi"><div class="num pass">{{ info.pass_rate || 0 }}%</div><div class="lbl">总通过率</div></div>
        <div class="page-card kpi"><div class="num fail">{{ info.bug_total || 0 }}</div><div class="lbl">发现缺陷</div></div>
      </div>

      <div class="page-card">
        <div class="section-head">
          <div>
            <h4 class="section-title">迭代进度</h4>
            <p class="section-desc">按版本号顺序推进，发布版本完成转测报告后方可归档任务</p>
          </div>
          <el-button v-if="writable" size="small" @click="openIteration">＋ 新增迭代</el-button>
        </div>

        <div v-if="iterations.length" class="timeline">
          <template v-for="(it, i) in iterations" :key="it.id">
            <div class="tl-node" :class="{ current: it.status === '进行中', release: it.is_release }" @click="goIteration(it)">
              <div class="tc-head">
                <span class="ver">{{ it.version_no || it.name }}</span>
                <el-tag :type="iterTag(it).type" size="small">{{ it.status }}</el-tag>
              </div>
              <div class="goal">{{ it.name !== (it.version_no || it.name) ? it.name : '迭代目标未填写' }}</div>
              <div class="tl-meta">{{ it.start_date || '未定' }} ~ {{ it.end_date || '未定' }}</div>
              <div class="tl-meta">需求 {{ it.covered_requirement_count }} · 用例 {{ it.case_count }} · 执行率 {{ iterExecRate(it) }}% · 通过率 {{ it.pass_rate }}%</div>
            </div>
            <div v-if="i < iterations.length - 1" class="tl-line" :class="{ done: it.stage >= 5 }" />
          </template>
          <div v-if="writable" class="tl-line" />
          <div v-if="writable" class="tl-add" @click="openIteration">＋ 新增迭代</div>
        </div>
        <el-empty v-else :image-size="60" description="尚未创建迭代版本">
          <el-button v-if="writable" type="primary" size="small" @click="openIteration">新增迭代</el-button>
        </el-empty>
      </div>

      <div class="page-card">
        <el-table :data="iterations" stripe>
          <el-table-column label="迭代版本 / 迭代目标" min-width="220">
            <template #default="{ row }">
              <div class="task-name">
                {{ row.version_no || row.name }}
                <el-tag v-if="row.is_release" type="success" size="small">发布版本</el-tag>
              </div>
              <div class="task-sub">{{ row.name !== (row.version_no || row.name) ? row.name : '—' }}</div>
            </template>
          </el-table-column>
          <el-table-column label="起止时间" width="190">
            <template #default="{ row }"><span class="muted">{{ row.start_date || '—' }} ~ {{ row.end_date || '—' }}</span></template>
          </el-table-column>
          <el-table-column prop="covered_requirement_count" label="覆盖需求" width="90" align="center" />
          <el-table-column prop="test_point_count" label="测试点" width="80" align="center" />
          <el-table-column prop="case_count" label="继承用例" width="90" align="center" />
          <el-table-column prop="execution_count" label="执行数" width="80" align="center" />
          <el-table-column label="执行率" width="110" align="center">
            <template #default="{ row }">
              <span :style="{ color: rateColor(parseFloat(iterExecRate(row))) }">{{ iterExecRate(row) }}%</span>
            </template>
          </el-table-column>
          <el-table-column label="通过率" width="140">
            <template #default="{ row }">
              <div class="rate" v-if="row.execution_count">
                <div class="track"><div class="fill" :style="{ width: row.pass_rate + '%', background: rateColor(row.pass_rate) }" /></div>
                <span class="val" :style="{ color: rateColor(row.pass_rate) }">{{ row.pass_rate }}%</span>
              </div>
              <span v-else class="muted">—</span>
            </template>
          </el-table-column>
          <el-table-column label="五阶段" width="130">
            <template #default="{ row }">
              <span class="stages">
                <span v-for="i in 5" :key="i" class="stage-dot" :class="{ done: i <= row.stage }" />
              </span>
              <span class="stage-label">{{ row.stage }}/5</span>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="95">
            <template #default="{ row }">
              <el-tag :type="iterTag(row).type" size="small">{{ row.status }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="测试报告" width="110" align="center">
            <template #default="{ row }">
              <el-button v-if="row.report_count" link type="primary"
                         :title="row.report_title ? `${row.report_title}${row.report_at ? ' · ' + row.report_at.slice(0, 16) : ''}` : ''"
                         @click="openLatestReport(row)">查看报告</el-button>
              <span v-else class="muted">—</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="170" fixed="right">
            <template #default="{ row }">
              <el-button link type="primary" @click="goIteration(row)">查看</el-button>
              <template v-if="writable">
                <el-button v-if="!row.is_release" link type="primary" :disabled="row.stage < 5"
                           :title="row.stage < 5 ? '需先完成执行记录与转测报告' : ''" @click="setRelease(row, true)">标记发布</el-button>
                <el-button v-else link type="warning" @click="setRelease(row, false)">取消发布</el-button>
              </template>
            </template>
          </el-table-column>
        </el-table>
        <div v-if="!iterations.length" class="tip-empty">暂无迭代，请先新增迭代版本后维护测试资产</div>
      </div>

      <!-- 发布产物：版本包 / 测试报告 / 测试原始数据，支持一键打包 -->
      <div class="page-card">
        <div class="section-head">
          <div>
            <h4 class="section-title">发布产物</h4>
            <p class="section-desc">存放发布版本包、测试报告、测试原始数据与版本发布说明；标记发布后自动生成覆盖多轮迭代的总体测试报告</p>
          </div>
          <div class="page-actions">
            <el-button v-if="canUploadArtifacts" type="primary" @click="openArtifactDialog">上传产物</el-button>
            <el-button v-if="writable && artifacts.release_version" :loading="reporting" @click="generateOverallReport">
              生成总体报告
            </el-button>
            <el-button v-if="writable && artifacts.release_version" :loading="noteOpening" @click="openReleaseNote">
              版本发布说明
            </el-button>
            <el-button v-if="artifacts.items.length" type="success" plain :loading="bundling" @click="downloadBundle">
              一键打包下载
            </el-button>
          </div>
        </div>

        <div v-if="!artifacts.release_version" class="tip-empty">
          请先在迭代列表中「标记发布」一个版本，之后即可上传发布产物并生成总体测试报告
        </div>
        <template v-else>
          <p class="artifact-hint">
            当前发布版本：<b>{{ artifacts.release_version }}</b>
            <span v-if="artifacts.overall_report">　总体报告生成时间：{{ (artifacts.overall_report.generated_at || '').slice(0, 16) }}</span>
          </p>
          <el-table :data="artifacts.items" stripe>
            <el-table-column label="类型" width="120" align="center">
              <template #default="{ row }"><el-tag size="small" effect="plain">{{ row.category }}</el-tag></template>
            </el-table-column>
            <el-table-column prop="file_name" label="文件名" min-width="240" show-overflow-tooltip />
            <el-table-column label="大小" width="100" align="right">
              <template #default="{ row }">{{ formatSize(row.size) }}</template>
            </el-table-column>
            <el-table-column label="上传时间" width="160">
              <template #default="{ row }">{{ (row.uploaded_at || '').slice(0, 16) }}</template>
            </el-table-column>
            <el-table-column label="操作" width="120" fixed="right">
              <template #default="{ row }">
                <el-button link type="primary" @click="downloadArtifact(row)">下载</el-button>
                <el-button v-if="writable" link type="danger" @click="removeArtifact(row)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
          <div v-if="!artifacts.items.length" class="tip-empty">暂无发布产物，请上传版本包、测试报告或版本发布说明</div>
        </template>
      </div>

      <!-- 上传产物：发布版本（压缩包）/ 测试报告（docx）/ 版本发布说明（docx） -->
      <el-dialog v-model="artifactDlg" title="上传产物" width="640px">
        <el-form label-width="120px">
          <el-form-item label="产物类型" required>
            <el-select v-model="artifactForm.category" style="width: 100%" @change="artifactForm.file = null">
              <el-option v-for="c in artifactCategories" :key="c.value"
                         :label="c.label" :value="c.value" />
            </el-select>
          </el-form-item>
          <el-form-item label="选择文件" required>
            <el-button @click="artifactInput?.click()">选择文件</el-button>
            <span class="artifact-file">{{ artifactForm.file?.name || '未选择文件' }}</span>
            <input ref="artifactInput" type="file" :accept="artifactAccept" style="display: none"
                   @change="onArtifactFileChange" />
            <div class="muted-tip">发布版本支持 zip/rar/7z 等压缩包；测试报告与版本发布说明仅支持 .docx</div>
          </el-form-item>
        </el-form>
        <template #footer>
          <el-button @click="artifactDlg = false">取消</el-button>
          <el-button type="primary" :loading="uploadingArtifact" @click="submitArtifact">上传</el-button>
        </template>
      </el-dialog>

      <LibraryTabs :campaign-id="Number(id)" :writable="libraryWritable" :scoped="true" />
    </div>

    <!-- 编辑任务 -->
    <el-dialog v-model="editDlg" title="编辑转测任务" width="640px">
      <el-form label-width="120px">
        <el-form-item label="任务名称" required>
          <el-input v-model="editForm.name" />
        </el-form-item>
        <el-form-item label="目标发布版本">
          <el-input v-model="editForm.target_version" />
        </el-form-item>
        <el-form-item label="计划发布日期">
          <el-date-picker v-model="editForm.plan_release_date" type="date" value-format="YYYY-MM-DD" style="width: 100%" />
        </el-form-item>
        <el-form-item label="说明">
          <el-input v-model="editForm.description" type="textarea" :rows="3" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editDlg = false">取消</el-button>
        <el-button type="primary" @click="saveEdit">保存</el-button>
      </template>
    </el-dialog>

    <!-- 新增迭代 -->
    <el-dialog v-model="iterDlg" title="新增迭代版本" width="640px">
      <el-form label-width="120px">
        <el-form-item label="迭代版本号" required>
          <el-input v-model="iterForm.version_no" placeholder="如：V2.1.3（任务内唯一）" />
        </el-form-item>
        <el-form-item label="迭代目标">
          <el-input v-model="iterForm.name" placeholder="如：遗留问题修复，准备发布" />
        </el-form-item>
        <el-form-item label="开始日期">
          <el-date-picker v-model="iterForm.start_date" type="date" value-format="YYYY-MM-DD" style="width: 100%" />
        </el-form-item>
        <el-form-item label="结束日期">
          <el-date-picker v-model="iterForm.end_date" type="date" value-format="YYYY-MM-DD" style="width: 100%" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="iterDlg = false">取消</el-button>
        <el-button type="primary" @click="createIteration">创建</el-button>
      </template>
    </el-dialog>

    <!-- 版本发布说明：自动生成部分只读展示，手动填写部分可保存复用 -->
    <el-dialog v-model="noteDlg" title="版本发布说明" width="920px" top="4vh" destroy-on-close>
      <div class="note-auto">
        <div class="note-auto-title">以下内容由转测记录自动生成</div>
        <div class="note-auto-grid">
          <div><span>产品名称</span>{{ noteAuto.product_name || '—' }}</div>
          <div><span>版本号</span>{{ noteAuto.version_no || '—' }}</div>
          <div><span>发布日期</span>{{ noteAuto.release_date || '—' }}</div>
          <div><span>新增功能</span>{{ (noteAuto.new_features || []).length }} 项</div>
          <div><span>已修复缺陷</span>{{ (noteAuto.fixes || []).length }} 个</div>
          <div><span>已知问题</span>{{ (noteAuto.known_issues || []).length }} 个</div>
        </div>
      </div>
      <el-form label-width="130px" class="note-form">
        <el-form-item label="版本类型">
          <div class="note-inline">
            <el-select v-model="noteForm.version_type" style="width:160px">
              <el-option v-for="t in ['正式版', '补丁版', '内测版']" :key="t" :label="t" :value="t" />
            </el-select>
            <span class="note-label">发布范围</span>
            <el-select v-model="noteForm.release_scope" style="width:220px">
              <el-option v-for="s in ['全量用户', '指定客户']" :key="s" :label="s" :value="s" />
            </el-select>
          </div>
        </el-form-item>
        <el-form-item label="版本概述">
          <el-input v-model="noteForm.overview" type="textarea" :rows="3"
                    placeholder="用 3~5 句话说明本版本定位与核心价值。例如：本版本聚焦【业务主题】，新增【核心能力】，优化【关键流程】，并修复了上一版本遗留的【N】个问题。建议【目标用户】升级。" />
        </el-form-item>
        <el-form-item label="兼容性说明">
          <el-input v-model="noteForm.incompatibles" type="textarea" :rows="3" placeholder="无则不填" />
        </el-form-item>
        <el-form-item label="升级注意事项">
          <el-input v-model="noteForm.upgrade_notes" type="textarea" :rows="3" placeholder="每行一条" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="noteDlg = false">取消</el-button>
        <el-button :loading="noteExporting" @click="exportReleaseNoteWord">下载 Word</el-button>
        <el-button type="primary" :loading="noteSaving" @click="saveReleaseNote">保存并生成</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import api from '../api'
import { userStore } from '../stores/user'
import LibraryTabs from '../components/LibraryTabs.vue'

const route = useRoute()
const router = useRouter()
const id = route.params.id
const loading = ref(false)
const info = ref({})

const editDlg = ref(false)
const editForm = reactive({ name: '', target_version: '', plan_release_date: '', description: '' })
const iterDlg = ref(false)
const iterForm = reactive({ version_no: '', name: '', start_date: '', end_date: '' })

const artifacts = ref({ release_version: '', categories: [], overall_report: null, items: [] })
const bundling = ref(false)
const reporting = ref(false)

// 上传产物：发布版本（压缩包）/ 测试报告（.docx）/ 版本发布说明（.docx）
const artifactDlg = ref(false)
const artifactInput = ref(null)
const uploadingArtifact = ref(false)
const artifactCategories = [
  { value: '发布版本包', label: '发布版本（压缩包）', accept: '.zip,.rar,.7z,.tar,.gz,.tgz,.bz2,.xz' },
  { value: '测试报告', label: '测试报告（.docx）', accept: '.docx' },
  { value: '发布说明', label: '版本发布说明（.docx）', accept: '.docx' },
]
const artifactForm = reactive({ category: '发布版本包', file: null })
const artifactAccept = computed(() => (
  artifactCategories.find(c => c.value === artifactForm.category)?.accept || ''))

function openArtifactDialog() {
  artifactForm.category = '发布版本包'
  artifactForm.file = null
  if (artifactInput.value) artifactInput.value.value = ''
  artifactDlg.value = true
}

function onArtifactFileChange(e) {
  artifactForm.file = e.target.files?.[0] || null
}

async function submitArtifact() {
  if (!artifactForm.file) {
    ElMessage.warning('请选择要上传的文件')
    return
  }
  const ext = artifactForm.file.name.toLowerCase().split('.').pop()
  const allowed = artifactAccept.value.split(',')
  if (!allowed.includes(`.${ext}`)) {
    ElMessage.warning(`当前产物类型仅支持 ${allowed.join(' / ')} 格式`)
    return
  }
  uploadingArtifact.value = true
  try {
    const fd = new FormData()
    fd.append('category', artifactForm.category)
    fd.append('file', artifactForm.file)
    await api.post(`/api/campaigns/${id}/artifacts`, fd,
      { headers: { 'Content-Type': 'multipart/form-data' } })
    ElMessage.success('产物已上传')
    artifactDlg.value = false
    await loadArtifacts()
  } finally { uploadingArtifact.value = false }
}

// 版本发布说明
const noteDlg = ref(false)
const noteOpening = ref(false)
const noteSaving = ref(false)
const noteExporting = ref(false)
const noteAuto = ref({})
const noteForm = reactive({
  version_type: '正式版', release_scope: '全量用户', overview: '',
  incompatibles: '',
  upgrade_notes: '',
})

const iterations = computed(() => info.value.iterations || [])
// 任务级执行率 = 已执行用例数（跨迭代去重）/ 范围并集内用例数（有效执行结果，UNEXECUTED 不计入）
const execRate = computed(() => (info.value.scope_case_count
  ? (info.value.executed_case_count / info.value.scope_case_count * 100).toFixed(1)
  : '0.0'))
// 单个迭代执行率 = 已执行记录数 / 范围内用例数
function iterExecRate(it) {
  return it && it.case_count ? ((it.execution_count || 0) / it.case_count * 100).toFixed(1) : '0.0'
}
const writable = computed(() => info.value.status !== 'archived' && (
  userStore.role === 'admin' || info.value.owner_id === userStore.id || info.value.created_by === userStore.id
))
const isAdmin = computed(() => userStore.role === 'admin')
// 需求库 / 用例库：管理员与研发人员可编辑（不受任务归属限制），访客只读
const libraryWritable = computed(() => info.value.status !== 'archived' && userStore.role !== 'guest')
const canUploadArtifacts = computed(() => writable.value && !!artifacts.value.release_version)

const statusTag = computed(() => {
  if (info.value.status === 'archived') return { text: '已归档', type: 'info' }
  if (info.value.can_archive) return { text: '待归档', type: 'warning' }
  return { text: '进行中', type: 'primary' }
})

const archiveTip = computed(() => (info.value.can_archive
  ? '' : '请先将一个迭代标记为发布版本，且该迭代完成执行记录与转测报告'))

function iterTag(it) {
  if (it.is_release) return { type: 'success' }
  if (it.stage >= 5) return { type: 'success' }
  if (it.stage > 0) return { type: 'warning' }
  return { type: 'info' }
}

function rateColor(rate) {
  return rate >= 95 ? '#67c23a' : rate >= 90 ? '#e6a23c' : '#f56c6c'
}

function goIteration(it) {
  router.push(`/versions/${id}/iterations/${it.id}`)
}

async function load() {
  loading.value = true
  try { info.value = await api.get(`/api/campaigns/${id}`) } finally { loading.value = false }
}

// ---------- 发布产物 ----------
async function loadArtifacts() {
  artifacts.value = await api.get(`/api/campaigns/${id}/artifacts`)
}

function formatSize(size) {
  if (!size) return '0 B'
  if (size >= 1024 * 1024) return `${(size / 1024 / 1024).toFixed(1)} MB`
  if (size >= 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${size} B`
}

function saveBlob(res, filename) {
  const blob = new Blob([res.data])
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.click()
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

async function downloadArtifact(row) {
  const res = await api.get(`/api/campaigns/${id}/artifacts/${row.id}/download`,
    { responseType: 'blob' })
  saveBlob(res, row.file_name)
}

async function removeArtifact(row) {
  await ElMessageBox.confirm(`确定删除「${row.file_name}」吗？`, '删除发布产物', { type: 'warning' })
  await api.delete(`/api/campaigns/${id}/artifacts/${row.id}`)
  ElMessage.success('已删除')
  await loadArtifacts()
}

async function downloadBundle() {
  bundling.value = true
  try {
    const res = await api.get(`/api/campaigns/${id}/artifacts/bundle`, { responseType: 'blob' })
    saveBlob(res, `${info.value.name || '转测任务'}_发布产物.zip`)
  } finally { bundling.value = false }
}

async function openReleaseNote() {
  noteOpening.value = true
  try {
    const data = await api.get(`/api/campaigns/${id}/release-note/form`)
    noteAuto.value = data.auto || {}
    Object.assign(noteForm, data.form || {})
    noteDlg.value = true
  } finally { noteOpening.value = false }
}

async function saveReleaseNote() {
  noteSaving.value = true
  try {
    const res = await api.post(`/api/campaigns/${id}/release-note`, { ...noteForm },
      { responseType: 'blob' })
    const d = new Date().toISOString().slice(0, 10).replace(/-/g, '')
    saveBlob(res, `${info.value.name || '转测任务'} 版本发布说明 ${d}.html`)
    noteDlg.value = false
    await loadArtifacts()
    ElMessage.success('版本发布说明已生成并归档')
  } finally { noteSaving.value = false }
}

async function exportReleaseNoteWord() {
  noteExporting.value = true
  try {
    const res = await api.post(`/api/campaigns/${id}/release-note/docx`, { ...noteForm },
      { responseType: 'blob' })
    const d = new Date().toISOString().slice(0, 10).replace(/-/g, '')
    saveBlob(res, `${info.value.name || '转测任务'} 版本发布说明 ${d}.docx`)
    ElMessage.success('Word 版本已下载，可直接编辑')
  } finally {
    noteExporting.value = false
  }
}

async function generateOverallReport() {
  reporting.value = true
  try {
    const res = await api.post(`/api/campaigns/${id}/report/overall/generate`,
      null, { responseType: 'blob' })
    const d = new Date().toISOString().slice(0, 10).replace(/-/g, '')
    saveBlob(res, `${info.value.name || '转测任务'} 总体测试报告 ${d}.html`)
    await Promise.all([load(), loadArtifacts()])
    ElMessage.success('总体测试报告已生成')
  } finally { reporting.value = false }
}

function openEdit() {
  Object.assign(editForm, {
    name: info.value.name, target_version: info.value.target_version,
    plan_release_date: info.value.plan_release_date, description: info.value.description,
  })
  editDlg.value = true
}

async function saveEdit() {
  if (!editForm.name.trim()) return ElMessage.warning('任务名称不能为空')
  await api.put(`/api/campaigns/${id}`, editForm)
  ElMessage.success('已保存')
  editDlg.value = false
  load()
}

async function archive() {
  const release = info.value.iterations?.find(r => r.is_release)
  const releaseVersion = release?.version_no || release?.name || '—'
  const artifactCount = artifacts.value.items.length
  const hasOverallReport = !!artifacts.value.overall_report
  const missing = []
  if (!artifactCount) missing.push('发布产物（版本包、测试报告、原始数据等）')
  if (!hasOverallReport) missing.push('总体测试报告（可在发布产物区手动生成）')
  const noteLines = [
    `发布版本：${releaseVersion}`,
    `发布产物：${artifactCount} 个文件${artifactCount ? '' : '（未上传）'}`,
    `总体测试报告：${hasOverallReport ? '已生成' : '未生成'}`,
  ]
  const extra = missing.length
    ? `\n\n⚠️ 本次归档以下内容尚未准备：\n · ${missing.join('\n · ')}`
    : '\n\n✅ 发布产物与总体测试报告均已就位。'
  try {
    await ElMessageBox.confirm(
      `归档后任务将进入只读状态，无法再上传发布产物、生成总体报告、编辑迭代、录入执行结果。\n\n${noteLines.join('\n')}${extra}\n\n确认继续归档？`,
      '归档转测任务 · 请谨慎操作',
      { type: 'warning', confirmButtonText: '确认归档', cancelButtonText: '我再检查一下',
        customStyle: { whiteSpace: 'pre-wrap' } },
    )
  } catch { return }
  await api.post(`/api/campaigns/${id}/archive`)
  ElMessage.success('任务已归档，发布数据已锁定')
  await Promise.all([load(), loadArtifacts()])
}

function openIteration() {
  Object.assign(iterForm, { version_no: '', name: '', start_date: '', end_date: '' })
  iterDlg.value = true
}

async function createIteration() {
  if (!iterForm.version_no.trim()) return ElMessage.warning('请填写迭代版本号')
  await api.post(`/api/campaigns/${id}/iterations`, iterForm)
  ElMessage.success('迭代创建成功')
  iterDlg.value = false
  load()
}

async function setRelease(row, release) {
  if (release) {
    await ElMessageBox.confirm(
      `将 ${row.version_no || row.name} 标记为发布版本？同一任务仅有一个发布版本。`, '标记发布版本',
      { type: 'warning' },
    )
  }
  const res = await api.put(`/api/campaigns/${id}/iterations/${row.id}/release`, { release })
  if (release) {
    const ap = res.autopackage || {}
    const parts = []
    if (ap.report_ok) parts.push('总体测试报告')
    if (ap.round_reports) parts.push(`${ap.round_reports} 份迭代测试报告`)
    if (ap.attachments) parts.push('执行原始附件总包')
    ElMessage.success(`已标记为发布版本；自动归档：${parts.join('、') || '无（当前迭代尚未生成测试报告或执行附件）'}`)
  } else {
    ElMessage.success('已取消发布标记')
  }
  await Promise.all([load(), loadArtifacts()])
}

async function openLatestReport(row) {
  if (/^https?:\/\//i.test(row.report_url || '')) {
    window.open(row.report_url, '_blank', 'noopener')
    return
  }
  const res = await api.get(`/api/rounds/${row.id}/report/latest`, { responseType: 'blob' })
  window.open(URL.createObjectURL(new Blob([res.data], { type: 'text/html;charset=utf-8' })), '_blank')
}

onMounted(async () => {
  await Promise.all([load(), loadArtifacts()])
})
</script>

<style scoped>
.back { display: inline-flex; align-items: center; gap: 6px; color: #409eff; font-size: 13px; cursor: pointer; margin-bottom: 12px; }
.back:hover { text-decoration: underline; }
.ro-tip { color: #e6a23c; font-size: 12px; margin-top: 8px; }
.kpi { text-align: center; padding: 16px 8px; border-top: 3px solid #409eff; }
.kpi:nth-child(2) { border-color: #409eff; }
.kpi:nth-child(3) { border-color: #e6a23c; }
.kpi:nth-child(4) { border-color: #67c23a; }
.kpi:nth-child(5) { border-color: #f56c6c; }
.kpi:nth-child(6) { border-color: #909399; }
.num.pass { color: #67c23a; }
.num.fail { color: #f56c6c; }
.timeline { display: flex; align-items: stretch; overflow-x: auto; padding: 6px 2px 2px; }
.tl-node { width: 236px; flex: none; border: 1px solid #ebeef5; border-radius: 8px; padding: 12px; background: #fff; cursor: pointer; }
.tl-node:hover { border-color: #409eff; }
.tl-node.current { border-color: #f5dab1; background: #fffdf9; }
.tl-node.release { border-color: #67c23a; }
.tc-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.ver { font-weight: 600; font-size: 14px; }
.goal { color: #606266; font-size: 12px; margin-top: 8px; }
.tl-meta { color: #909399; font-size: 12px; margin-top: 6px; }
.tl-line { flex: 1; min-width: 24px; height: 2px; background: #dcdfe6; align-self: center; position: relative; }
.tl-line.done { background: #b3e19d; }
.tl-line::after { content: ""; position: absolute; right: -1px; top: -3px; border-left: 6px solid #dcdfe6; border-top: 4px solid transparent; border-bottom: 4px solid transparent; }
.tl-line.done::after { border-left-color: #b3e19d; }
.tl-add { width: 120px; flex: none; border: 1px dashed #c0c4cc; border-radius: 8px; display: flex; align-items: center; justify-content: center; color: #909399; font-size: 13px; background: #fbfcfe; cursor: pointer; }
.tl-add:hover { border-color: #409eff; color: #409eff; }
.task-name { font-weight: 600; display: flex; align-items: center; gap: 6px; }
.task-sub { color: #909399; font-size: 12px; margin-top: 4px; }
.muted { color: #909399; }
.rate { display: flex; align-items: center; gap: 8px; }
.track { width: 66px; height: 6px; background: #ebeef5; border-radius: 3px; overflow: hidden; }
.fill { height: 100%; border-radius: 3px; }
.val { font-size: 12px; min-width: 42px; }
.stages { display: inline-flex; align-items: center; gap: 4px; }
.stage-dot { width: 16px; height: 5px; border-radius: 2px; background: #ebeef5; }
.stage-dot.done { background: #67c23a; }
.stage-label { font-size: 12px; color: #909399; margin-left: 4px; }
.tip-empty { text-align: center; color: #909399; font-size: 13px; padding: 24px 0; }
.artifact-hint { color: #606266; font-size: 13px; margin: 4px 0 12px; }
.artifact-hint b { color: #303133; }
.note-auto { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 12px 14px; margin-bottom: 16px; }
.note-auto-title { font-size: 13px; font-weight: 600; color: #1e40af; margin-bottom: 10px; }
.note-auto-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px 20px; font-size: 13px; color: #303133; }
.note-auto-grid span { color: #909399; margin-right: 8px; }
.note-inline { display: flex; align-items: center; gap: 12px; }
.note-label { color: #606266; font-size: 13px; }
.note-form :deep(.el-textarea__inner) { font-size: 13px; }
.artifact-file { margin-left: 10px; font-size: 13px; color: #606266; }
.muted-tip { width: 100%; margin-top: 6px; font-size: 12px; color: #909399; line-height: 1.5; }
</style>
