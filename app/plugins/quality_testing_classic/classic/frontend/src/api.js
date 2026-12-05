// axios 封装：自动带 token / 401 跳登录 / 错误提示
// 注意：responseType='blob' 的响应（Excel/PDF 下载）不走统一 data 解包，
//       必须保留 Blob 原样给调用方；否则 new Blob([非 blob 值]) 会生成损坏文件
import axios from 'axios'
import { ElMessage } from 'element-plus'
import { userStore } from './stores/user'
import router from './router'

const api = axios.create({ timeout: 60000 })

api.interceptors.request.use((cfg) => {
  if (userStore.token) cfg.headers.Authorization = `Bearer ${userStore.token}`
  return cfg
})

async function extractErrorDetail(err) {
  const data = err.response?.data
  if (data instanceof Blob) {
    try {
      const text = await data.text()
      const obj = JSON.parse(text)
      return obj.detail
    } catch { /* 不是 JSON，保持原值 */ }
  }
  return data?.detail
}

api.interceptors.response.use(
  (res) => {
    // blob / arraybuffer 响应原样返回，由调用方处理 .data
    if (res.config.responseType === 'blob' || res.config.responseType === 'arraybuffer') {
      return res
    }
    return res.data
  },
  async (err) => {
    const status = err.response?.status
    const detail = await extractErrorDetail(err)
    if (status === 401) {
      userStore.clear()
      router.push('/session-expired')
      ElMessage.error('登录已过期，请重新登录')
    } else {
      ElMessage.error(typeof detail === 'string' && detail ? detail : '请求失败')
    }
    return Promise.reject(err)
  }
)

export default api
