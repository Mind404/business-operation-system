<!-- 缺陷跟踪：独立缺陷库；仅缺陷描述必填，关联项按填写情况自动联动用例执行统计 -->
<template>
  <div class="page-stack" v-loading="loading">
    <div class="page-card">
      <div class="page-head">
        <div>
          <h3 class="page-title">缺陷跟踪</h3>
          <p class="page-sub">缺陷编号由系统自动生成；填写迭代与用例后自动关联执行统计，其余关联项均为选填</p>
        </div>
        <div class="page-actions">
          <el-select v-model="campaignId" placeholder="全部转测任务" clearable style="width: 240px" @change="onCampaignChange">
            <el-option v-for="c in campaigns" :key="c.id" :value="c.id" :label="c.name" />
          </el-select>
          <el-select v-model="roundId" placeholder="全部迭代" clearable style="width: 180px" @change="load">
            <el-option v-for="r in rounds" :key="r.id" :value="r.id" :label="r.version_no || r.name" />
          </el-select>
          <el-button @click="load">刷新</el-button>
          <el-button type="primary" @click="openCreate">新增缺陷</el-button>
        </div>
      </div>
    </div>

    <div class="kpi-grid cols-4">
      <div class="page-card kpi"><div class="num">{{ bugs.length }}</div><div class="lbl">缺陷总数</div></div>
      <div class="page-card kpi"><div class="num warn">{{ locatingCount }}</div><div class="lbl">待定位</div></div>
      <div class="page-card kpi"><div class="num fail">{{ openCount }}</div><div class="lbl">待修复</div></div>
      <div class="page-card kpi"><div class="num pass">{{ closedCount }}</div><div class="lbl">已解决</div></div>
    </div>

    <div class="page-card">
      <div class="toolbar">
        <el-input v-model="keyword" clearable placeholder="缺陷描述 / 禅道链接 / 需求 / 用例" style="width: 280px" @keyup.enter="load" />
        <el-button type="primary" @click="load">查询</el-button>
        <el-button v-if="isAdmin" :disabled="!selected.length" @click="openBulkEdit">批量编辑</el-button>
        <el-button v-if="isAdmin" type="danger" plain :disabled="!selected.length" @click="bulkDelete">批量删除</el-button>
      </div>
      <el-table ref="tableRef" :data="bugs" row-key="id" stripe @selection-change="onSelectionChange">
        <el-table-column type="selection" width="45" reserve-selection />
        <el-table-column prop="defect_no" label="缺陷编号" width="110">
          <template #default="{ row }"><el-tag size="small" type="danger" effect="plain">{{ row.defect_no }}</el-tag></template>
        </el-table-column>
        <el-table-column label="缺陷描述" min-width="220" show-overflow-tooltip>
          <template #default="{ row }">
            <a v-if="isUrl(row.description)" :href="row.description" target="_blank" rel="noopener">{{ row.description }}</a>
            <span v-else>{{ row.description }}</span>
          </template>
        </el-table-column>
        <el-table-column label="关联需求" min-width="180" show-overflow-tooltip>
          <template #default="{ row }">
            <span v-if="row.requirement_title">{{ row.requirement_code }} {{ row.requirement_title }}</span>
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column label="关联测试点" min-width="160" show-overflow-tooltip>
          <template #default="{ row }">
            <span v-if="row.test_point_title">{{ row.test_point_no }} {{ row.test_point_title }}</span>
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column label="关联用例" min-width="180" show-overflow-tooltip>
          <template #default="{ row }">
            <el-link v-if="row.case_no" type="primary" :underline="false" @click="goCase(row)">{{ row.case_name }}</el-link>
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column label="所属版本" width="130">
          <template #default="{ row }">
            <el-link v-if="row.version" type="primary" :underline="false" @click="goIteration(row)">{{ row.version }}</el-link>
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column label="执行结果" width="100" align="center">
          <template #default="{ row }">
            <el-tag v-if="row.exec_result" size="small" :type="row.exec_result === 'pass' ? 'success' : 'danger'">{{ row.exec_result.toUpperCase() }}</el-tag>
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column label="禅道" width="80" align="center">
          <template #default="{ row }">
            <el-link v-if="row.zentao_url" type="primary" :href="row.zentao_url" target="_blank" :underline="false">查看</el-link>
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column label="缺陷状态" width="100" align="center">
          <template #default="{ row }">
            <el-tag size="small" :type="statusTag(row.status)">{{ row.status }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="140" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openEdit(row)">编辑</el-button>
            <el-button v-if="isAdmin" link type="danger" @click="removeDefect(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <div class="table-foot">共 {{ bugs.length }} 条缺陷记录</div>
    </div>

    <!-- 新增缺陷：除缺陷描述外均为选填 -->
    <el-dialog v-model="createDlg" title="新增缺陷" width="720px">
      <el-form label-width="120px">
        <el-form-item label="需求类别">
          <el-select v-model="createReqSource" clearable style="width: 100%"
                     placeholder="全部类别，可先按类别缩小需求范围" @change="onCreateSourceChange">
            <el-option v-for="s in REQ_SOURCES" :key="s" :label="s" :value="s" />
          </el-select>
        </el-form-item>
        <el-form-item label="关联需求">
          <el-select v-model="createForm.requirement_id" filterable clearable style="width: 100%"
                     placeholder="可选，选择后自动筛选该需求下的关联用例" @change="onRequirementChange">
            <el-option v-for="r in createReqOptions" :key="r.id" :value="r.id"
                       :label="`${r.code || '无编号'} ${r.title}`" />
          </el-select>
        </el-form-item>
        <el-form-item label="关联用例">
          <el-select v-model="createForm.case_id" filterable remote clearable :remote-method="searchCreateCases"
                     :loading="caseLoading" style="width: 100%"
                     placeholder="可选，输入用例编号或标题搜索">
            <el-option v-for="c in createCases" :key="c.id" :value="c.id" :label="`${c.code || '无编号'} ${c.title}`" />
          </el-select>
        </el-form-item>
        <el-form-item label="转测任务">
          <el-select v-model="createForm.campaign_id" clearable style="width: 100%" @change="onCreateCampaignChange">
            <el-option v-for="c in campaigns.filter(x => x.status !== 'archived')" :key="c.id" :value="c.id" :label="c.name" />
          </el-select>
        </el-form-item>
        <el-form-item label="所属版本">
          <el-select v-model="createForm.round_id" filterable clearable style="width: 100%"
                     placeholder="可选，选择该缺陷所属的迭代版本" @change="onCreateRoundChange">
            <el-option v-for="r in createRoundOptions" :key="r.id" :value="r.id"
                       :label="`${r.version_no || r.name}${createForm.campaign_id ? '' : (r.campaign_name ? '（' + r.campaign_name + '）' : '')}`" />
          </el-select>
        </el-form-item>
        <el-form-item label="缺陷描述" required>
          <el-input v-model="createForm.description" type="textarea" :rows="3" placeholder="必填：缺陷现象、编号或文字说明" />
        </el-form-item>
        <el-form-item label="禅道链接">
          <el-input v-model="createForm.zentao_url" placeholder="可选：禅道缺陷 http(s) 链接" />
        </el-form-item>
        <el-form-item label="缺陷状态">
          <el-select v-model="createForm.status" style="width: 100%">
            <el-option v-for="s in DEFECT_STATUSES" :key="s" :label="s" :value="s" />
          </el-select>
        </el-form-item>
        <p class="small-tip">除缺陷描述外均为选填；同时选择迭代与用例时，系统会自动创建/更新执行记录并统计执行结果</p>
      </el-form>
      <template #footer>
        <el-button @click="createDlg = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="saveCreate">保存</el-button>
      </template>
    </el-dialog>

    <!-- 编辑缺陷：描述、状态、禅道链接、关联需求 -->
    <el-dialog v-model="editDlg" title="编辑缺陷" width="720px">
      <el-form label-width="120px">
        <el-form-item label="缺陷编号"><el-tag size="small" type="danger" effect="plain">{{ editForm.defect_no }}</el-tag></el-form-item>
        <el-form-item label="所属版本">
          <el-select v-model="editForm.round_id" filterable clearable style="width: 100%"
                     placeholder="可选，选择该缺陷所属的迭代版本">
            <el-option v-for="r in editRounds" :key="r.id" :value="r.id"
                       :label="`${r.version_no || r.name}${r.campaign_name ? '（' + r.campaign_name + '）' : ''}`" />
          </el-select>
        </el-form-item>
        <el-form-item label="缺陷描述" required>
          <el-input v-model="editForm.description" type="textarea" :rows="3" placeholder="缺陷现象、编号或文字说明" />
        </el-form-item>
        <el-form-item label="禅道链接">
          <el-input v-model="editForm.zentao_url" placeholder="可选：禅道缺陷 http(s) 链接" />
        </el-form-item>
        <el-form-item label="需求类别">
          <el-select v-model="editReqSource" clearable style="width: 100%"
                     placeholder="全部类别，可先按类别缩小需求范围" @change="onEditSourceChange">
            <el-option v-for="s in REQ_SOURCES" :key="s" :label="s" :value="s" />
          </el-select>
        </el-form-item>
        <el-form-item label="关联需求">
          <el-select v-model="editForm.requirement_id" filterable clearable style="width: 100%"
                     placeholder="可选，选择后自动筛选该需求下的测试点与用例" @change="onEditRequirementChange">
            <el-option v-for="r in editReqOptions" :key="r.id" :value="r.id"
                       :label="`${r.code || '无编号'} ${r.title}`" />
          </el-select>
        </el-form-item>
        <el-form-item label="关联测试点">
          <el-select v-model="editForm.test_point_id" filterable clearable style="width: 100%"
                     :disabled="!editForm.requirement_id"
                     placeholder="可选，仅显示所选需求下的测试点">
            <el-option v-for="p in editPoints" :key="p.id" :value="p.id"
                       :label="`${p.code || '无编号'} ${p.title}`" />
          </el-select>
        </el-form-item>
        <el-form-item label="关联用例">
          <el-select v-model="editForm.case_id" filterable clearable style="width: 100%"
                     :disabled="!editForm.requirement_id"
                     placeholder="可选，仅显示所选需求下的用例">
            <el-option v-for="c in editCases" :key="c.id" :value="c.id"
                       :label="`${c.code || '无编号'} ${c.title}`" />
          </el-select>
        </el-form-item>
        <el-form-item label="缺陷状态">
          <el-select v-model="editForm.status" style="width: 100%">
            <el-option v-for="s in DEFECT_STATUSES" :key="s" :label="s" :value="s" />
          </el-select>
        </el-form-item>
        <p class="small-tip">禅道链接与关联执行记录的备注自动保持一致；保存后执行记录中的缺陷描述会同步更新</p>
      </el-form>
      <template #footer>
        <el-button @click="editDlg = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="saveEdit">保存</el-button>
      </template>
    </el-dialog>

    <!-- 批量编辑：留空的项不修改 -->
    <el-dialog v-model="bulkDlg" :title="`批量编辑缺陷（已选 ${selected.length} 条）`" width="720px">
      <el-form label-width="120px">
        <el-form-item label="缺陷状态">
          <el-select v-model="bulkForm.status" clearable style="width: 100%" placeholder="留空则不修改">
            <el-option v-for="s in DEFECT_STATUSES" :key="s" :label="s" :value="s" />
          </el-select>
        </el-form-item>
        <el-form-item label="缺陷描述">
          <el-input v-model="bulkForm.description" type="textarea" :rows="3"
                    placeholder="留空则不修改；填写后统一覆盖所选缺陷的描述" />
        </el-form-item>
        <el-form-item label="禅道链接">
          <el-input v-model="bulkForm.zentao_url" placeholder="留空则不修改；填写后统一覆盖所选缺陷的禅道链接" />
        </el-form-item>
        <el-form-item label="需求类别">
          <el-select v-model="bulkReqSource" clearable style="width: 100%"
                     placeholder="全部类别，可先按类别缩小需求范围" @change="onBulkSourceChange">
            <el-option v-for="s in REQ_SOURCES" :key="s" :label="s" :value="s" />
          </el-select>
        </el-form-item>
        <el-form-item label="关联需求">
          <el-select v-model="bulkForm.requirement_id" filterable clearable style="width: 100%"
                     placeholder="留空则不修改；选择后自动筛选测试点与用例" @change="onBulkRequirementChange">
            <el-option v-for="r in bulkReqOptions" :key="r.id" :value="r.id"
                       :label="`${r.code || '无编号'} ${r.title}`" />
          </el-select>
        </el-form-item>
        <el-form-item label="关联测试点">
          <el-select v-model="bulkForm.test_point_id" filterable clearable style="width: 100%"
                     :disabled="!bulkForm.requirement_id"
                     placeholder="留空则不修改，仅显示所选需求下的测试点">
            <el-option v-for="p in bulkPoints" :key="p.id" :value="p.id"
                       :label="`${p.code || '无编号'} ${p.title}`" />
          </el-select>
        </el-form-item>
        <el-form-item label="关联用例">
          <el-select v-model="bulkForm.case_id" filterable clearable style="width: 100%"
                     :disabled="!bulkForm.requirement_id"
                     placeholder="留空则不修改，仅显示所选需求下的用例">
            <el-option v-for="c in bulkCases" :key="c.id" :value="c.id"
                       :label="`${c.code || '无编号'} ${c.title}`" />
          </el-select>
        </el-form-item>
        <p class="small-tip">仅修改已填写项；切换到新需求且未指定新的测试点/用例时，所选缺陷原有的测试点、用例关联会被清空</p>
      </el-form>
      <template #footer>
        <el-button @click="bulkDlg = false">取消</el-button>
        <el-button type="primary" :loading="bulkSaving" @click="saveBulkEdit">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import api from '../api'
import { userStore } from '../stores/user'

const router = useRouter()

const DEFECT_STATUSES = ['待定位', '待修复', '已解决']
const isAdmin = computed(() => userStore.role === 'admin')

const campaigns = ref([])
const requirements = ref([])
const rounds = ref([])
const campaignId = ref('')
const roundId = ref('')
const keyword = ref('')
const bugs = ref([])
const loading = ref(false)
const selected = ref([])
const tableRef = ref(null)

function onSelectionChange(rows) {
  selected.value = rows
}

const locatingCount = computed(() => bugs.value.filter(b => b.status === '待定位').length)
const openCount = computed(() => bugs.value.filter(b => b.status === '待修复').length)
const closedCount = computed(() => bugs.value.filter(b => b.status === '已解决').length)

function isUrl(v) {
  return /^https?:\/\//i.test((v || '').trim())
}

function statusTag(s) {
  return { 待定位: 'warning', 待修复: 'danger', 已解决: 'success' }[s] || 'info'
}

// 跳转：用例标题 → 测试资产用例设计并直接打开该用例编辑框；所属版本 → 版本转测迭代
function goCase(row) {
  if (row.case_id) {
    router.push({ path: '/requirements', query: { tab: 'cases', caseId: row.case_id } })
    return
  }
  router.push({ path: '/requirements', query: { tab: 'cases', keyword: row.case_no } })
}
function goIteration(row) {
  router.push(`/versions/${row.campaign_id}/iterations/${row.round_id}`)
}

// ---------- 新增缺陷 ----------
const REQ_SOURCES = ['新增设计', '回归缺陷', '基线功能']

// 按「需求类别」快速筛选关联需求下拉
function filterReqsBySource(source) {
  if (!source) return requirements.value
  return requirements.value.filter(r => (r.source || '') === source)
}

const createDlg = ref(false)
const creating = ref(false)
const createRounds = ref([])
const createCases = ref([])
const caseLoading = ref(false)
const createReqSource = ref('')
const createReqOptions = computed(() => filterReqsBySource(createReqSource.value))
const createForm = reactive({
  campaign_id: '', round_id: '', requirement_id: '', case_id: '',
  description: '', zentao_url: '', status: '待修复',
})

// 新增缺陷：所属版本与编辑弹窗保持一致，未选任务时展示全部可访问版本
const createRoundOptions = computed(() => {
  const active = new Set(campaigns.value.filter(c => c.status !== 'archived').map(c => c.id))
  const rows = createRounds.value.filter(r => active.has(r.campaign_id))
  if (!createForm.campaign_id) return rows
  return rows.filter(r => r.campaign_id === createForm.campaign_id)
})

function onCreateSourceChange() {
  createForm.requirement_id = ''
  createForm.case_id = ''
  searchCreateCases('')
}

async function openCreate() {
  Object.assign(createForm, {
    campaign_id: '', round_id: '', requirement_id: '', case_id: '',
    description: '', zentao_url: '', status: '待修复',
  })
  createReqSource.value = ''
  createCases.value = []
  createDlg.value = true
  createRounds.value = await api.get('/api/rounds')
  searchCreateCases('')
}

function onCreateCampaignChange() {
  const hit = createRounds.value.find(r => r.id === createForm.round_id)
  if (hit && hit.campaign_id !== createForm.campaign_id) createForm.round_id = ''
}

// 选中版本后自动带出所属转测任务，避免任务与版本不一致
function onCreateRoundChange(id) {
  const hit = createRounds.value.find(r => r.id === id)
  if (hit) createForm.campaign_id = hit.campaign_id
}

// 选中关联需求后，用例下拉自动筛选该需求下的关联用例
function onRequirementChange() {
  createForm.case_id = ''
  searchCreateCases('')
}

async function searchCreateCases(kw) {
  caseLoading.value = true
  try {
    const params = {}
    if (kw) params.keyword = kw
    if (createForm.requirement_id) params.requirement_id = createForm.requirement_id
    createCases.value = await api.get('/api/library/test-cases', { params })
  } finally { caseLoading.value = false }
}

async function saveCreate() {
  if (!createForm.description.trim()) { ElMessage.warning('请填写缺陷描述'); return }
  creating.value = true
  try {
    const payload = { description: createForm.description.trim(), status: createForm.status }
    if (createForm.campaign_id) payload.campaign_id = createForm.campaign_id
    if (createForm.round_id) payload.round_id = createForm.round_id
    if (createForm.requirement_id) payload.requirement_id = createForm.requirement_id
    if (createForm.case_id) payload.case_id = createForm.case_id
    if (createForm.zentao_url.trim()) payload.zentao_url = createForm.zentao_url.trim()
    const res = await api.post('/api/analytics/bugs', payload)
    ElMessage.success(`缺陷已登记：${res.defect_no}`)
    createDlg.value = false
    await load()
  } finally { creating.value = false }
}

// ---------- 编辑缺陷 ----------
const editDlg = ref(false)
const saving = ref(false)
const editPoints = ref([])
const editCases = ref([])
const editRounds = ref([])
const editForm = reactive({
  id: null, defect_no: '', description: '', status: '待修复',
  zentao_url: '', requirement_id: '', test_point_id: '', case_id: '',
  round_id: '',
})
const editReqSource = ref('')
const editReqOptions = computed(() => filterReqsBySource(editReqSource.value))

function onEditSourceChange() {
  editForm.requirement_id = ''
  editForm.test_point_id = ''
  editForm.case_id = ''
  loadEditOptions()
}

// 选中关联需求后，测试点/用例下拉自动筛选为当前需求下的集合
async function loadEditOptions() {
  editPoints.value = []
  editCases.value = []
  if (!editForm.requirement_id) return
  const params = { requirement_id: editForm.requirement_id }
  const [points, cases] = await Promise.all([
    api.get('/api/library/test-points', { params }),
    api.get('/api/library/test-cases', { params }),
  ])
  editPoints.value = points
  editCases.value = cases
}

function onEditRequirementChange() {
  editForm.test_point_id = ''
  editForm.case_id = ''
  loadEditOptions()
}

async function openEdit(row) {
  Object.assign(editForm, {
    id: row.id, defect_no: row.defect_no, description: row.description,
    status: row.status,
    // 禅道链接自动关联执行记录备注（尚未填写链接时带出备注内容）
    zentao_url: row.zentao_url || row.exec_remark || '',
    requirement_id: row.requirement_id || '',
    test_point_id: row.test_point_id || '',
    case_id: row.case_id || '',
    round_id: row.round_id || '',
  })
  // 需求类别默认取关联需求的类别，保证下拉中能看到当前需求
  const linked = requirements.value.find(r => r.id === (row.requirement_id || 0))
  editReqSource.value = linked ? (linked.source || '') : ''
  editDlg.value = true
  editRounds.value = await api.get('/api/rounds')
  loadEditOptions()
}

async function saveEdit() {
  if (!editForm.description.trim()) { ElMessage.warning('请填写缺陷描述'); return }
  saving.value = true
  try {
    await api.put(`/api/analytics/bugs/${editForm.id}`, {
      description: editForm.description.trim(), status: editForm.status,
      zentao_url: editForm.zentao_url.trim(),
      requirement_id: editForm.requirement_id || 0,
      test_point_id: editForm.test_point_id || 0,
      case_id: editForm.case_id || 0,
      round_id: editForm.round_id || 0,
    })
    ElMessage.success('缺陷已更新')
    editDlg.value = false
    await load()
  } finally { saving.value = false }
}

// ---------- 批量编辑 / 批量删除（仅管理员） ----------
const bulkDlg = ref(false)
const bulkSaving = ref(false)
const bulkPoints = ref([])
const bulkCases = ref([])
const bulkReqSource = ref('')
const bulkReqOptions = computed(() => filterReqsBySource(bulkReqSource.value))
const bulkForm = reactive({
  status: '', description: '', zentao_url: '',
  requirement_id: '', test_point_id: '', case_id: '',
})

function onBulkSourceChange() {
  bulkForm.requirement_id = ''
  bulkForm.test_point_id = ''
  bulkForm.case_id = ''
  bulkPoints.value = []
  bulkCases.value = []
}

function openBulkEdit() {
  Object.assign(bulkForm, { status: '', description: '', zentao_url: '',
                            requirement_id: '', test_point_id: '', case_id: '' })
  bulkReqSource.value = ''
  bulkPoints.value = []
  bulkCases.value = []
  bulkDlg.value = true
}

// 选中关联需求后，测试点/用例下拉自动筛选为当前需求下的集合
async function loadBulkOptions() {
  bulkPoints.value = []
  bulkCases.value = []
  if (!bulkForm.requirement_id) return
  const params = { requirement_id: bulkForm.requirement_id }
  const [points, cases] = await Promise.all([
    api.get('/api/library/test-points', { params }),
    api.get('/api/library/test-cases', { params }),
  ])
  bulkPoints.value = points
  bulkCases.value = cases
}

function onBulkRequirementChange() {
  bulkForm.test_point_id = ''
  bulkForm.case_id = ''
  loadBulkOptions()
}

async function saveBulkEdit() {
  if (!bulkForm.status && !bulkForm.description.trim()
      && !bulkForm.zentao_url.trim() && !bulkForm.requirement_id) {
    ElMessage.warning('请至少填写一项需要修改的内容')
    return
  }
  const payload = { ids: selected.value.map(r => r.id) }
  if (bulkForm.status) payload.status = bulkForm.status
  if (bulkForm.description.trim()) payload.description = bulkForm.description.trim()
  if (bulkForm.zentao_url.trim()) payload.zentao_url = bulkForm.zentao_url.trim()
  if (bulkForm.requirement_id) payload.requirement_id = bulkForm.requirement_id
  if (bulkForm.test_point_id) payload.test_point_id = bulkForm.test_point_id
  if (bulkForm.case_id) payload.case_id = bulkForm.case_id
  bulkSaving.value = true
  try {
    const out = await api.put('/api/analytics/bugs/bulk', payload)
    ElMessage.success(`已更新 ${out.updated} 条缺陷`)
    bulkDlg.value = false
    tableRef.value?.clearSelection()
    await load()
  } finally { bulkSaving.value = false }
}

async function bulkDelete() {
  try {
    await ElMessageBox.confirm(
      `已选中 ${selected.value.length} 条缺陷。删除后仅从缺陷列表移除，不会删除关联的需求、测试点、用例，` +
      '也不会修改已有的用例执行结果记录；请到「用例执行」中更新相关用例的执行结果记录。',
      '批量删除缺陷',
      { type: 'warning', confirmButtonText: '确认删除', cancelButtonText: '取消' })
  } catch { return }
  const out = await api.post('/api/analytics/bugs/bulk-delete',
                             { ids: selected.value.map(r => r.id) })
  ElMessage.success(`已删除 ${out.deleted} 条缺陷，请记得更新相关用例的执行结果记录`)
  tableRef.value?.clearSelection()
  await load()
}

// ---------- 删除缺陷（仅管理员） ----------
async function removeDefect(row) {
  try {
    await ElMessageBox.confirm(
      '删除后仅该条缺陷从缺陷列表移除：不会删除关联的需求、测试点、用例，' +
      '也不会修改已有的用例执行结果记录。请到「用例执行」中更新该用例的执行结果记录。',
      '删除缺陷',
      { type: 'warning', confirmButtonText: '确认删除', cancelButtonText: '取消' })
  } catch { return }
  await api.delete(`/api/analytics/bugs/${row.id}`)
  ElMessage.success('缺陷已删除，请记得更新用例执行结果记录')
  await load()
}

async function load() {
  loading.value = true
  try {
    const params = {}
    if (campaignId.value) params.campaign_id = campaignId.value
    if (roundId.value) params.round_id = roundId.value
    if (keyword.value) params.keyword = keyword.value
    bugs.value = await api.get('/api/analytics/bugs', { params })
  } finally { loading.value = false }
}

async function onCampaignChange() {
  roundId.value = ''
  if (campaignId.value) {
    rounds.value = await api.get('/api/rounds', { params: { campaign_id: campaignId.value } })
  } else {
    rounds.value = await api.get('/api/rounds')
  }
  load()
}

onMounted(async () => {
  const [campaignList, reqList] = await Promise.all([
    api.get('/api/campaigns'), api.get('/api/library/requirements'),
  ])
  campaigns.value = campaignList
  requirements.value = reqList
  rounds.value = await api.get('/api/rounds')
  await load()
})
</script>

<style scoped>
.kpi { text-align: center; padding: 16px 8px; border-top: 3px solid #e6a23c; }
.kpi .num.warn { color: #e6a23c; }
.kpi .num.fail { color: #f56c6c; }
.kpi .num.pass { color: #67c23a; }
.small-tip { color: #909399; font-size: 12px; margin: 0 0 0 90px; }
</style>
