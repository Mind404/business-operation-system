// 路由定义与登录守卫
import { createRouter, createWebHashHistory } from 'vue-router'
import { userStore } from '../stores/user'

const routes = [
  { path: '/session-expired', component: () => import('../views/SessionExpired.vue'), meta: { plain: true } },
  { path: '/login', redirect: '/session-expired' },
  { path: '/', redirect: '/overview' },
  { path: '/overview', component: () => import('../views/Overview.vue') },
  { path: '/versions', component: () => import('../views/Versions.vue') },
  { path: '/versions/:id/iterations/:iterId', component: () => import('../views/VersionDetail.vue') },
  { path: '/versions/:id', component: () => import('../views/CampaignDetail.vue') },
  { path: '/iterations/:id', component: () => import('../views/VersionDetail.vue') },
  { path: '/requirements', component: () => import('../views/Requirements.vue') },
  { path: '/bugs', component: () => import('../views/Bugs.vue') },
  { path: '/feedback', redirect: '/settings?tab=feedback' },
  { path: '/settings', component: () => import('../views/Settings.vue') },

  // 旧路径重定向，避免历史链接失效
  { path: '/dashboard', redirect: '/overview' },
  { path: '/rounds', redirect: '/versions' },
  { path: '/rounds/:id', redirect: (to) => `/iterations/${to.params.id}` },
  { path: '/archive', redirect: '/versions' },
  { path: '/cases', redirect: (to) => ({ path: '/requirements', query: { ...to.query, tab: 'cases' } }) },
  { path: '/admin', redirect: '/settings' },
]

const router = createRouter({ history: createWebHashHistory(), routes })

router.beforeEach((to) => {
  if (to.path !== '/session-expired' && !userStore.token) return '/session-expired'
  if (to.meta.admin && userStore.role !== 'admin') return '/overview'
  return true
})

export default router
