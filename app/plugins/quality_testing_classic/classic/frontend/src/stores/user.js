// modified by AI: 新建文件 - 用户登录态管理（轻量响应式 store，不引入 pinia）
import { reactive } from 'vue'

const KEY = 'td_user'

function load() {
  try { return JSON.parse(localStorage.getItem(KEY)) || {} } catch { return {} }
}

export const userStore = reactive({
  token: load().token || '',
  id: load().id || 0,
  username: load().username || '',
  displayName: load().displayName || '',
  role: load().role || 'user',
  save(data) {
    this.token = data.token
    this.id = data.user.id
    this.username = data.user.username
    this.displayName = data.user.display_name
    this.role = data.user.role
    localStorage.setItem(KEY, JSON.stringify({
      token: this.token, id: this.id, username: this.username,
      displayName: this.displayName, role: this.role,
    }))
  },
  clear() {
    this.token = ''
    localStorage.removeItem(KEY)
  },
})
