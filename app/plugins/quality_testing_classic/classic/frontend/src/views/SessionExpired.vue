<template>
  <div class="expired-wrap">
    <div class="expired-card">
      <h2>登录态已失效</h2>
      <p>本系统已改为平台统一账号，不再提供独立登录与密码。</p>
      <p>请返回平台，从「部门测试（经典版）」入口重新进入。</p>
      <el-button type="primary" @click="back">返回平台</el-button>
    </div>
  </div>
</template>

<script setup>
function back() {
  // iframe 内无法读取跨域 top，但允许导航；referrer 就是平台入口页
  try {
    const target = document.referrer || '/'
    if (window.top && window.top !== window) window.top.location.href = target
    else window.location.href = target
  } catch {
    window.location.href = document.referrer || '/'
  }
}
</script>

<style scoped>
.expired-wrap { min-height: 100vh; display: flex; align-items: center; justify-content: center; background: #eef2f7; }
.expired-card { width: 460px; padding: 34px 38px; background: #fff; border: 1px solid #e5e7eb; border-radius: 12px; box-shadow: 0 8px 28px rgba(15,23,42,.06); }
h2 { margin: 0 0 14px; font-size: 20px; color: #111827; }
p { margin: 0 0 10px; color: #4b5563; font-size: 14px; line-height: 1.7; }
.el-button { margin-top: 12px; }
</style>
