<!-- 系统设置：问题反馈（全员）+ 产品字典 / 标准模板（管理员）；用户与备份由平台承接 -->
<template>
  <div class="page-stack">
    <div class="page-card">
      <div class="page-head">
        <div>
          <h3 class="page-title">系统设置</h3>
          <p class="page-sub">问题反馈、产品字典维护、标准导入模板下载</p>
        </div>
      </div>
      <el-tabs v-model="tab">
        <el-tab-pane label="问题反馈" name="feedback" />
        <el-tab-pane label="系统白皮书" name="whitepaper" />
        <el-tab-pane v-if="isAdmin" label="产品与字典" name="dict" />
        <el-tab-pane v-if="isAdmin" label="标准模板" name="template" />
      </el-tabs>
    </div>

    <!-- ============ 问题反馈 ============ -->
    <div v-if="tab === 'feedback'" class="page-card">
      <div class="section-head">
        <div>
          <h4 class="section-title">提交反馈</h4>
          <p class="section-desc">遇到问题或有优化建议，欢迎随时反馈</p>
        </div>
      </div>
      <el-form :model="submitForm" label-width="90px" class="feedback-form">
        <el-row :gutter="12">
          <el-col :span="8">
            <el-form-item label="反馈类型" required>
              <el-select v-model="submitForm.category" style="width: 100%">
                <el-option v-for="c in CATEGORIES" :key="c" :label="c" :value="c" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="16">
            <el-form-item label="联系方式">
              <el-input v-model="submitForm.contact" placeholder="选填，便于管理员联系你" />
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="所在页面">
          <el-input v-model="submitForm.page_path" readonly />
        </el-form-item>
        <el-form-item label="反馈内容" required>
          <el-input v-model="submitForm.content" type="textarea" :rows="4"
                    placeholder="请描述遇到的问题或优化建议" />
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="submitting" @click="saveSubmit">提交反馈</el-button>
        </el-form-item>
      </el-form>

      <el-divider>我的反馈</el-divider>

      <div class="toolbar">
        <el-select v-if="isAdmin" v-model="statusFilter" clearable placeholder="全部状态" style="width: 130px" @change="loadFeedback">
          <el-option label="待处理" value="待处理" />
          <el-option label="已处理" value="已处理" />
        </el-select>
        <el-input v-model="keyword" clearable placeholder="反馈内容 / 联系方式" style="width: 220px" @keyup.enter="loadFeedback" />
        <el-button @click="loadFeedback">查询</el-button>
      </div>

      <el-table :data="feedbacks" stripe>
        <el-table-column prop="created_at" label="提交时间" width="160" />
        <el-table-column prop="category" label="类型" width="100" align="center">
          <template #default="{ row }">
            <el-tag size="small" :type="row.category === '优化建议' ? 'warning' : 'info'">{{ row.category }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="content" label="反馈内容" min-width="260" show-overflow-tooltip />
        <el-table-column prop="page_path" label="所在页面" width="160" show-overflow-tooltip />
        <el-table-column v-if="isAdmin" prop="created_by_name" label="提交人" width="100" />
        <el-table-column prop="contact" label="联系方式" width="120" show-overflow-tooltip />
        <el-table-column prop="status" label="状态" width="90" align="center">
          <template #default="{ row }">
            <el-tag size="small" :type="row.status === '已处理' ? 'success' : 'warning'">{{ row.status }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="reply" label="处理回复" min-width="180" show-overflow-tooltip>
          <template #default="{ row }">{{ row.reply || '—' }}</template>
        </el-table-column>
        <el-table-column v-if="isAdmin" label="操作" width="110" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openReply(row)">处理</el-button>
            <el-button link type="danger" @click="remove(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <div class="table-foot">共 {{ feedbacks.length }} 条反馈</div>
    </div>

    <!-- ============ 系统白皮书 ============ -->
    <div v-if="tab === 'whitepaper'" class="page-card whitepaper-wrap">
      <div class="wp-header">
        <div>
          <h4 class="page-title" style="margin:0">版本测试系统白皮书</h4>
          <p class="page-sub" style="margin:4px 0 0">当前版本 V1.2 · 浏览器直接渲染，可 Ctrl+P 另存为 PDF</p>
        </div>
        <div>
          <el-button link type="primary" @click="openWhitepaper">新窗口打开</el-button>
          <el-button link type="primary" @click="downloadWhitepaper">下载 HTML</el-button>
        </div>
      </div>
      <div v-loading="wpLoading" class="wp-frame-wrap">
        <el-alert v-if="wpError" type="warning" :closable="false" show-icon
                  title="白皮书加载失败" :description="wpError" style="margin-bottom: 12px" />
        <iframe v-else-if="wpSrc" :src="wpSrc" class="wp-frame" />
      </div>
      <p class="wp-fallback-tip">
        无法在线查看时，可点击右上角「下载 HTML」保存到本地后用浏览器打开查看（下策兜底入口，内容与在线版一致）
      </p>
    </div>

    <div v-else-if="tab === 'dict'" class="page-card">
      <el-empty :image-size="80" description="产品与字典维护待接入">
        <p class="empty-sub">计划支持：维护产品/模块字典、测试类型与分类选项，统一各版本导入数据的口径</p>
      </el-empty>
    </div>

    <div v-else-if="tab === 'template'" class="page-stack">
      <div class="page-card">
        <div class="section-head">
          <div>
            <h4 class="section-title">标准模板下载</h4>
            <p class="section-desc">与各业务页面「下载模板」一致，填写后在对应入口导入</p>
          </div>
        </div>
        <el-table :data="templates" stripe>
          <el-table-column prop="name" label="模板" min-width="180" />
          <el-table-column prop="usage" label="用途与导入入口" min-width="360" show-overflow-tooltip />
          <el-table-column label="操作" width="100" align="center">
            <template #default="{ row }">
              <el-button link type="primary" @click="downloadTemplate(row.kind)">下载</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <!-- 反馈处理弹窗（管理员） -->
    <el-dialog v-model="replyDlg" title="处理反馈" width="640px">
      <el-form label-width="120px">
        <el-form-item label="反馈内容"><div class="reply-content">{{ replyForm.content }}</div></el-form-item>
        <el-form-item label="处理状态" required>
          <el-select v-model="replyForm.status" style="width: 100%">
            <el-option label="待处理" value="待处理" />
            <el-option label="已处理" value="已处理" />
          </el-select>
        </el-form-item>
        <el-form-item label="处理回复">
          <el-input v-model="replyForm.reply" type="textarea" :rows="3" placeholder="回复反馈人处理结果或优化计划" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="replyDlg = false">取消</el-button>
        <el-button type="primary" @click="saveReply">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import api from '../api'
import { downloadTemplate, saveBlob } from '../download'
import { userStore } from '../stores/user'

const route = useRoute()
const CATEGORIES = ['使用问题', '优化建议', '其他']
const isAdmin = computed(() => userStore.role === 'admin')

// 白皮书：走专用接口 /api/whitepaper（后端多候选路径查找，不依赖 /docs 静态目录挂载），
// 静态目录缺失时接口仍可返回内容；确实缺文件时给出明确提示，保留下载入口兜底
const WP_API = '/api/whitepaper'
const wpLoading = ref(false)
const wpError = ref('')
const wpSrc = ref('')

async function loadWhitepaper() {
  if (wpLoading.value) return
  wpLoading.value = true
  wpError.value = ''
  try {
    const res = await api.get(WP_API, { responseType: 'blob' })
    if (wpSrc.value) URL.revokeObjectURL(wpSrc.value)
    wpSrc.value = URL.createObjectURL(res.data)
  } catch (e) {
    wpSrc.value = ''
    wpError.value = '无法从服务端读取白皮书文件（部署目录缺少 docs/quality-testing-whitepaper/）。' +
      '可点击「下载 HTML」重试，若同样失败请联系管理员补齐部署文件。'
  } finally { wpLoading.value = false }
}
function openWhitepaper() { window.open(wpSrc.value || WP_API, '_blank') }
async function downloadWhitepaper() {
  const res = await api.get(`${WP_API}/download`, { responseType: 'blob' })
  saveBlob(res.data, '版本测试系统白皮书.html')
}

const defaultTab = 'feedback'
const tab = ref(route.query.tab || defaultTab)
// 权限兜底：非管理员强制切到 feedback
watch(tab, (val) => {
  if (val === 'dict' && !isAdmin.value) {
    tab.value = 'feedback'
  }
})
// 进入白皮书页签时按需加载（blob 失败可感知，直接 iframe 无法识别 404）
watch(tab, (val) => { if (val === 'whitepaper') loadWhitepaper() })

// ============ 反馈 ============
const feedbacks = ref([])
const submitting = ref(false)
const statusFilter = ref('')
const keyword = ref('')

const submitForm = reactive({
  category: '使用问题', content: '', page_path: route.fullPath, contact: '',
})

const replyDlg = ref(false)
const replyForm = reactive({ id: null, content: '', status: '已处理', reply: '' })

async function saveSubmit() {
  if (!submitForm.content.trim()) return ElMessage.warning('请填写反馈内容')
  submitting.value = true
  try {
    await api.post('/api/feedback', {
      category: submitForm.category, content: submitForm.content.trim(),
      page_path: submitForm.page_path, contact: submitForm.contact.trim(),
    })
    ElMessage.success('反馈已提交，感谢你的建议')
    submitForm.content = ''
    submitForm.contact = ''
    await loadFeedback()
  } finally { submitting.value = false }
}

async function loadFeedback() {
  const params = {}
  if (statusFilter.value) params.status = statusFilter.value
  if (keyword.value) params.keyword = keyword.value
  feedbacks.value = await api.get('/api/feedback', { params })
}

function openReply(row) {
  Object.assign(replyForm, {
    id: row.id, content: row.content,
    status: row.status === '待处理' ? '已处理' : row.status, reply: row.reply || '',
  })
  replyDlg.value = true
}

async function saveReply() {
  await api.put(`/api/feedback/${replyForm.id}`, {
    status: replyForm.status, reply: replyForm.reply,
  })
  ElMessage.success('反馈已处理')
  replyDlg.value = false
  await loadFeedback()
}

async function remove(row) {
  await ElMessageBox.confirm('确定删除该条反馈吗？', '提示', { type: 'warning' })
  await api.delete(`/api/feedback/${row.id}`)
  ElMessage.success('已删除')
  await loadFeedback()
}

const templates = [
  { kind: 'req-points', name: '需求+测试点合并导入模板', usage: '导入入口：测试资产 → 需求分析 → 导入（推荐，需求与测试点一次导入）' },
  { kind: 'requirements', name: '需求导入模板', usage: '导入入口：测试资产 → 需求分析 → 导入（仅需求部分）' },
  { kind: 'test-points', name: '测试点导入模板', usage: '导入入口：测试资产 → 需求分析 → 导入（仅测试点部分）' },
  { kind: 'test-cases', name: '用例导入模板', usage: '导入入口：测试资产 → 用例设计 → 导入' },
]

onMounted(async () => {
  if (tab.value === 'feedback' || tab.value === defaultTab) {
    tab.value = defaultTab
    await loadFeedback()
  }
})
</script>

<style scoped>
.reply-content { white-space: pre-wrap; color: #475569; line-height: 1.7; }
.feedback-form { max-width: 900px; }
.table-foot { text-align: right; color: #909399; font-size: 12px; margin-top: 6px; }
.whitepaper-wrap { padding: 12px; }
.wp-header { display: flex; justify-content: space-between; align-items: center; padding: 0 4px 10px; border-bottom: 1px solid #ebeef5; margin-bottom: 12px; }
.wp-frame-wrap { min-height: 520px; }
.wp-frame { width: 100%; height: calc(100vh - 280px); min-height: 520px; border: 1px solid #ebeef5; border-radius: 6px; background: #fff; }
.wp-fallback-tip { color: #909399; font-size: 12px; margin: 8px 4px 0; }
</style>
