<!-- 测试资产总库：跨任务共用的需求、测试点、用例与追溯矩阵 -->
<template>
  <div class="page-stack">
    <div class="page-card">
      <div class="page-head">
        <div>
          <h3 class="page-title">测试资产</h3>
          <p class="page-sub">测试资产总库（跨转测任务共用）；需求类别支持按「新增设计 / 回归缺陷 / 基线功能」筛选，并可按体制类型筛选</p>
        </div>
      </div>
    </div>

    <LibraryTabs :writable="writable"
                 :initial-tab="initialTab"
                 :initial-case-keyword="initialCaseKeyword"
                 :initial-case-id="initialCaseId"
                 :full-library="true" />
  </div>
</template>

<script setup>
import { ref, computed } from 'vue'
import { useRoute } from 'vue-router'
import { userStore } from '../stores/user'
import LibraryTabs from '../components/LibraryTabs.vue'

const route = useRoute()

const TABS = ['requirements', 'testpoints', 'cases', 'trace']
const initialTab = ref(TABS.includes(route.query.tab) ? route.query.tab : 'requirements')
// 缺陷跟踪等页面带用例编号跳转时，定位并打开对应用例
const initialCaseKeyword = ref(route.query.keyword || '')
// 缺陷跟踪点击关联用例时携带用例 ID，进入页面后直接打开该用例编辑框
const initialCaseId = computed(() => (route.query.caseId ? Number(route.query.caseId) : 0))

// 测试资产总库：管理员与测试人员可编辑，访客只读
const writable = computed(() => userStore.role !== 'guest')
</script>
