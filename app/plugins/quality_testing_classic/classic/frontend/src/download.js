// 标准模板下载与文件保存
import api from './api'

const TEMPLATE_NAMES = {
  requirements: '需求导入模板.xlsx',
  'test-points': '测试点导入模板.xlsx',
  'req-points': '需求测试点合并导入模板.xlsx',
  'test-cases': '用例导入模板.xlsx',
}

export async function downloadTemplate(kind) {
  const res = await api.get(`/api/templates/${kind}`, { responseType: 'blob' })
  saveBlob(res.data, TEMPLATE_NAMES[kind] || `${kind}.xlsx`)
}

export function saveBlob(blob, filename) {
  const url = URL.createObjectURL(new Blob([blob]))
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.click()
  URL.revokeObjectURL(url)
}
