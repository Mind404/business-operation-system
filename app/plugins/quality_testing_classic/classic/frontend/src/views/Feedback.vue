<!-- 系统使用问题及优化反馈：所有用户可提交，管理员统一查看与回复 -->
<template>
  <div class="page-stack" v-loading="loading">
    <div class="page-card">
      <div class="page-head">
        <div>
          <h3 class="page-title">问题反馈</h3>
          <p class="page-sub">提交系统使用问题或优化建议，管理员会统一跟进处理</p>
        </div>
        <div class="page-actions">
          <el-select v-if="isAdmin" v-model="status" clearable placeholder="全部状态" style="width: 130px" @change="load">
            <el-option label="待处理" value="待处理" />
            <el-option label="已处理" value="已处理" />
          </el-select>
          <el-input v-model="keyword" clearable placeholder="反馈内容 / 联系方式" style="width: 220px" @keyup.enter="load" />
          <el-button @click="load">查询</el-button>
          <el-button type="primary" @click="openSubmit">提交反馈</el-button>
        </div>
      </div>
    </div>

    <div class="page-card">
      <el-table :data="items" stripe>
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
      <div class="table-foot">共 {{ items.length }} 条反馈</div>
    </div>

    <el-dialog v-model="submitDlg" title="提交反馈" width="640px">
      <el-form label-width="120px">
        <el-form-item label="反馈类型" required>
          <el-select v-model="form.category" style="width: 100%">
            <el-option v-for="c in CATEGORIES" :key="c" :label="c" :value="c" />
          </el-select>
        </el-form-item>
        <el-form-item label="反馈内容" required>
          <el-input v-model="form.content" type="textarea" :rows="4" placeholder="请描述遇到的问题或优化建议" />
        </el-form-item>
        <el-form-item label="所在页面">
          <el-input v-model="form.page_path" readonly />
        </el-form-item>
        <el-form-item label="联系方式">
          <el-input v-model="form.contact" placeholder="选填，便于管理员联系你" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="submitDlg = false">取消</el-button>
        <el-button type="primary" :loading="submitting" @click="saveSubmit">提交</el-button>
      </template>
    </el-dialog>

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
import { ref, reactive, computed, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import api from '../api'
import { userStore } from '../stores/user'

const route = useRoute()
const CATEGORIES = ['使用问题', '优化建议', '其他']
const isAdmin = computed(() => userStore.role === 'admin')

const items = ref([])
const loading = ref(false)
const status = ref('')
const keyword = ref('')

const submitDlg = ref(false)
const submitting = ref(false)
const form = reactive({ category: '使用问题', content: '', page_path: '', contact: '' })

function openSubmit() {
  Object.assign(form, {
    category: '使用问题', content: '', contact: '',
    page_path: route.fullPath,
  })
  submitDlg.value = true
}

async function saveSubmit() {
  if (!form.content.trim()) return ElMessage.warning('请填写反馈内容')
  submitting.value = true
  try {
    await api.post('/api/feedback', {
      category: form.category, content: form.content.trim(),
      page_path: form.page_path, contact: form.contact.trim(),
    })
    ElMessage.success('反馈已提交，感谢你的建议')
    submitDlg.value = false
    await load()
  } finally { submitting.value = false }
}

const replyDlg = ref(false)
const replyForm = reactive({ id: null, content: '', status: '已处理', reply: '' })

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
  await load()
}

async function remove(row) {
  await ElMessageBox.confirm('确定删除该条反馈吗？', '提示', { type: 'warning' })
  await api.delete(`/api/feedback/${row.id}`)
  ElMessage.success('已删除')
  await load()
}

async function load() {
  loading.value = true
  try {
    const params = {}
    if (status.value) params.status = status.value
    if (keyword.value) params.keyword = keyword.value
    items.value = await api.get('/api/feedback', { params })
  } finally { loading.value = false }
}

onMounted(load)
</script>

<style scoped>
.reply-content { white-space: pre-wrap; color: #475569; line-height: 1.7; }
</style>
