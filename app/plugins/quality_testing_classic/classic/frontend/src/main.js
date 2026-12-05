// modified by AI: 新建文件 - 前端入口：注册 Element Plus / 路由 / 全局样式
import { createApp } from 'vue'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import 'element-plus/dist/index.css'
import App from './App.vue'
import router from './router'
import { userStore } from './stores/user'
import './style.css'

const app = createApp(App)

// 平台免登：插件 iframe 带入 ?sso=<token> 时，直接换成本系统登录态再进页面
async function consumePlatformSso() {
  const token = new URLSearchParams(window.location.search).get('sso')
  if (!token) return
  try {
    const res = await fetch('/api/auth/me', {
      headers: { Authorization: `Bearer ${token}` },
    })
    if (res.ok) userStore.save({ token, user: await res.json() })
  } catch {
    // 免登失败时保持原登录态，由路由守卫跳转登录页
  } finally {
    // 解析后立即从地址栏移除 token，避免泄漏到历史记录
    history.replaceState(null, '', window.location.pathname + window.location.hash)
  }
}

// 顺序很重要：先换登录态、再安装路由。
// app.use(router) 会立刻解析首次路由并跑守卫，如果那时 token 还没写进 store，
// 守卫会把 #/overview 直接改写成 #/login——即使 token 随后写入，也已经停在登录页了。
async function boot() {
  await consumePlatformSso()
  app.use(ElementPlus, { locale: zhCn })
  app.use(router)
  app.mount('#app')
}

boot()
