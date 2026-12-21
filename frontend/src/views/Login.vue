<script setup lang="ts">
import { t } from '../i18n'
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, ApiError } from '../api'
import { errText } from '../format'
import Brand from '../components/Brand.vue'
import Track from '../components/Track.vue'
import { user } from '../store'

// 一次真实的崩溃恢复（deploy/demo.sh --crash）的时间点，单位秒
const at = (s: number) => new Date(s * 1000).toISOString()
const SAMPLE = ([[1, 'start', 1], [3, 'checkpoint', 1], [6, 'checkpoint', 1], [39, 'lease_expired', 1], [40, 'start', 2], [43, 'checkpoint', 2], [45, 'checkpoint', 2], [47, 'checkpoint', 2], [48, 'done', 2]] as const)
  .map(([s, type, attempt], i) => ({ seq: i + 1, type, attempt, message: null, payload: null, created_at: at(s) }))

const route = useRoute()
const router = useRouter()
const username = ref('')
const password = ref('')
const registering = ref(false)
const busy = ref(false)
const error = ref('')

// 只接受站内路径：next 来自地址栏，别人可以发来 ?next=//evil.com 的链接
function nextPath() {
  const next = route.query.next
  return typeof next === 'string' && /^\/(?![/\\])/.test(next) && !next.startsWith('/login') ? next : '/'
}

function explain(e: unknown) {
  if (e instanceof ApiError && e.status === 401) return t('用户名或密码不正确')
  if (e instanceof ApiError && e.status === 409) return t('这个用户名已经有人用了，换一个试试')
  return errText(e)
}

async function submit() {
  busy.value = true
  error.value = ''
  try {
    if (registering.value) await api.register(username.value, password.value)
    await api.login(username.value, password.value)
    // 登录过期后换了账号：整页刷新，内存里不留上一个人的任务和草稿
    if (user.value && user.value.username !== username.value) location.assign(nextPath())
    else router.replace(nextPath())
  } catch (e) {
    error.value = explain(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <main class="wrap">
    <form class="login" @submit.prevent="submit">
      <Brand />
      <h1>{{ registering ? t('创建账号') : t('登录') }}</h1>
      <label>{{ t('用户名') }}
        <input v-model="username" class="input" name="username" autocomplete="username" required autofocus
          v-bind="registering ? { minlength: 3, maxlength: 64, pattern: '[a-z0-9_\\-]+', title: t('小写字母、数字、下划线或连字符') } : {}" />
        <small v-if="registering">{{ t('至少 3 位，可用小写字母、数字、- 和 _') }}</small>
      </label>
      <label>{{ t('密码') }}
        <input v-model="password" class="input" name="password" type="password" required
          :minlength="registering ? 8 : undefined" :autocomplete="registering ? 'new-password' : 'current-password'" />
        <small v-if="registering">{{ t('至少 8 位') }}</small>
      </label>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <button class="btn primary" :disabled="busy">{{ busy ? t('请稍候…') : registering ? t('创建并登录') : t('登录') }}</button>
      <p class="switch">{{ registering ? t('已有账号？') : t('还没有账号？') }}
        <button type="button" @click="registering = !registering; error = ''">{{ registering ? t('去登录') : t('创建一个') }}</button>
      </p>
    </form>
    <section class="story" aria-hidden="true">
      <h2>{{ t('把编程任务交给 Agent，') }}<br />{{ t('拿回代码和测试结果。') }}</h2>
      <Track :events="SAMPLE" :from="at(0)" :to="at(48)" :now="0" />
      <p>{{ t('斜纹那一段，执行任务的机器失联了。另一台从最近的检查点接着做完。') }}</p>
    </section>
  </main>
</template>

<style scoped>
.wrap { min-height: 100dvh; display: grid; grid-template-columns: minmax(320px, 460px) 1fr; background: var(--side); }
.login { display: grid; align-content: center; gap: 16px; padding: 40px 48px; background: var(--bg); }
h1 { margin-top: 20px; }
p { margin: 0; }
label { display: grid; gap: 6px; font-size: 13px; color: var(--fg-2); }
small { font-size: 12px; color: var(--muted); }
.btn { height: 40px; }
.switch { font-size: 13px; color: var(--muted); }
.switch button { padding: 0; border: 0; background: none; color: var(--fg); text-decoration: underline; text-underline-offset: 3px; cursor: pointer; }
.story { align-self: center; max-width: 640px; padding: 48px; }
.story h2 { font-size: clamp(24px, 2.6vw, 36px); line-height: 1.4; }
.story .track { margin: 28px 0 10px; }
.story p { color: var(--fg-2); }
@media (max-width: 860px) { .wrap { grid-template-columns: 1fr; } .story { display: none; } .login { padding: 32px 24px; } }
</style>
