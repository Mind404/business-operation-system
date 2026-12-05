<!-- 根组件：侧边栏布局 + 登录页路由出口 -->
<template>
  <router-view v-if="$route.meta.plain" />
  <el-container v-else-if="userStore.token" style="height: 100%">
    <el-aside width="200px" class="aside">
      <div class="logo">版本测试系统</div>
      <el-menu router :default-active="activeMenu" class="menu"
               background-color="#1d2535" text-color="#c6cbd4" active-text-color="#409eff">
        <el-menu-item v-for="m in menus" :key="m.path" :index="m.path">{{ m.label }}</el-menu-item>
        <el-menu-item index="/settings">系统设置</el-menu-item>
      </el-menu>
      <div class="user-box">
        <div class="user-name">{{ userStore.displayName }}（{{ roleLabel }}）</div>
        <div class="user-hint">账号与权限由平台统一管理</div>
      </div>
    </el-aside>
    <el-main style="padding: 20px; overflow: auto;">
      <router-view />
    </el-main>
  </el-container>
  <router-view v-else />
</template>

<script setup>
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { userStore } from './stores/user'

const route = useRoute()

const menus = [
  { path: '/overview', label: '质量总览' },
  { path: '/versions', label: '版本转测' },
  { path: '/requirements', label: '测试资产' },
  { path: '/bugs', label: '缺陷跟踪' },
]

// 角色显示名：admin 管理员 / user 研发人员 / guest 访客
const ROLE_LABELS = { admin: '管理员', user: '研发人员', guest: '访客' }
const roleLabel = computed(() => ROLE_LABELS[userStore.role] || '研发人员')

// 版本详情等子路径高亮父级菜单
const activeMenu = computed(() => {
  if (route.path.startsWith('/versions')) return '/versions'
  if (route.path.startsWith('/settings')) return '/settings'
  return route.path
})

</script>

<style scoped>
.aside { background: #1d2535; display: flex; flex-direction: column; }
.logo { color: #fff; font-size: 17px; font-weight: bold; padding: 20px 16px; }
.menu { border-right: none; flex: 1; }
.user-box { padding: 14px 16px; border-top: 1px solid #2c3447; }
.user-name { color: #fff; font-size: 13px; margin-bottom: 8px; }
.user-hint { color:#8b98ad; font-size:12px; margin-top:2px; }
</style>
