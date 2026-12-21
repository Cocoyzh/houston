<script setup lang="ts">
// 设置页（P0.5）：账户、偏好、模型、API Keys。页签放在地址里：/settings/model
import { computed, ref } from 'vue'
import { api, ApiError } from '../api'
import { errText } from '../format'
import { locale, t } from '../i18n'
import { prefs, type Theme } from '../prefs'
import { ask, llmKeys, loadLlmKeys, toast, user } from '../store'
import ApiKeys from './ApiKeys.vue'
import Model from './Model.vue'

const props = defineProps<{ tab?: string }>()
const tab = computed(() => props.tab || 'prefs')
const NAV = [['account', '账户'], ['prefs', '偏好'], ['model', '模型凭证'], ['keys', 'API Keys']] as const
if (!llmKeys.value) loadLlmKeys()

// ---- 改密码 ----
const pw = ref<{ current: string; next: string; again: string } | null>(null)
const pwBusy = ref(false)
const pwError = ref('')
async function changePassword() {
  const f = pw.value!
  if (f.next !== f.again) {
    pwError.value = t('两次输入的新密码不一样')
    return
  }
  pwBusy.value = true
  pwError.value = ''
  try {
    await api.changePassword(f.current, f.next)
    pw.value = null
    toast(t('密码已修改。其他设备上的登录已失效'))
  } catch (e) {
    pwError.value = e instanceof ApiError && e.status === 403 ? t('当前密码不正确') : errText(e)
  } finally {
    pwBusy.value = false
  }
}

async function logout() {
  const yes = await ask({ title: t('登出？'), body: t('没提交的草稿会丢掉。'), action: t('登出') })
  if (!yes) return
  await api.logout().catch(() => {})
  location.assign('/login') // 整页刷新：内存里不留上一个人的任务和草稿
}

// ---- 通知：开的时候顺便向浏览器要权限 ----
const canNotify = typeof Notification !== 'undefined'
const denied = ref(canNotify && Notification.permission === 'denied')
async function toggleNotify() {
  if (prefs.notify) {
    prefs.notify = false
    return
  }
  const p = await Notification.requestPermission()
  denied.value = p === 'denied'
  prefs.notify = p === 'granted'
}

const THEMES: [Theme, string][] = [['system', '跟随系统'], ['light', '浅色'], ['dark', '深色']]
const defaultKey = computed(() => llmKeys.value?.find((k) => k.id === prefs.keyId))
</script>

<template>
  <div class="settings">
    <nav class="snav" :aria-label="t('设置')">
      <RouterLink v-for="[k, l] in NAV" :key="k" :to="`/settings/${k}`" :class="{ on: tab === k }">{{ t(l) }}</RouterLink>
    </nav>
    <div class="body">
      <h1>{{ t(NAV.find(([k]) => k === tab)![1]) }}</h1>

      <template v-if="tab === 'account'">
        <section class="group">
          <div class="item"><div>{{ t('用户名') }}<div class="d">{{ user?.username }}</div></div></div>
          <div class="item">
            <div>{{ t('密码') }}<div class="d">{{ t('修改后，其他设备和浏览器上的登录都会失效') }}</div></div>
            <button v-if="!pw" class="btn small" @click="pw = { current: '', next: '', again: '' }">{{ t('修改密码') }}</button>
          </div>
          <form v-if="pw" class="pw" @submit.prevent="changePassword">
            <label>{{ t('当前密码') }}<input v-model="pw.current" class="input" type="password" required autocomplete="current-password" /></label>
            <label>{{ t('新密码') }}<input v-model="pw.next" class="input" type="password" required minlength="8" autocomplete="new-password" /></label>
            <label>{{ t('再输一遍新密码') }}<input v-model="pw.again" class="input" type="password" required minlength="8" autocomplete="new-password" /></label>
            <p v-if="pwError" class="error" role="alert">{{ pwError }}</p>
            <div class="acts"><button class="btn primary small" :disabled="pwBusy">{{ t('保存') }}</button><button type="button" class="btn small" @click="pw = null; pwError = ''">{{ t('取消') }}</button></div>
          </form>
          <div class="item"><div>{{ t('登出') }}<div class="d">{{ t('整页刷新，内存里不留数据') }}</div></div><button class="btn small danger" @click="logout">{{ t('登出') }}</button></div>
        </section>
        <p class="note">{{ t('API Key 不受改密码影响，不用了请在 API Keys 里作废。') }}</p>
      </template>

      <template v-else-if="tab === 'prefs'">
        <section class="group">
          <h2>{{ t('界面') }}</h2>
          <div class="item">
            <div>{{ t('语言') }}<div class="d">{{ t('只翻译界面。Agent 的回复和日志保持原样') }}</div></div>
            <div class="seg sm"><button :class="{ on: locale === 'zh' }" @click="locale = 'zh'">中文</button><button :class="{ on: locale === 'en' }" @click="locale = 'en'">English</button></div>
          </div>
          <div class="item">
            <div>{{ t('主题') }}</div>
            <div class="seg sm"><button v-for="[k, l] in THEMES" :key="k" :class="{ on: prefs.theme === k }" @click="prefs.theme = k">{{ t(l) }}</button></div>
          </div>
        </section>
        <section class="group">
          <h2>{{ t('通知') }}</h2>
          <div class="item">
            <div>{{ t('任务完成或失败时通知我') }}
              <div class="d">{{ !canNotify ? t('这个浏览器不支持通知') : denied ? t('浏览器拒绝了通知权限，需要在浏览器的网站设置里打开') : t('浏览器通知。切到别的标签页也能知道；页面关着时不会通知') }}</div>
            </div>
            <button class="toggle" role="switch" :aria-checked="prefs.notify" :disabled="!canNotify" :aria-label="t('任务完成或失败时通知我')" @click="toggleNotify" />
          </div>
        </section>
        <section class="group">
          <h2>{{ t('新建任务的默认值') }}</h2>
          <div class="item">
            <div>{{ t('模型凭证') }}<div class="d">{{ t('不选就用上次用的那份') }}</div></div>
            <select v-model="prefs.keyId" class="select" @change="prefs.model = ''">
              <option value="">{{ t('上次用的') }}</option>
              <option v-for="k in llmKeys" :key="k.id" :value="k.id">{{ k.name }}</option>
            </select>
          </div>
          <div v-if="defaultKey" class="item">
            <div>{{ t('模型') }}<div class="d">{{ t('每一轮都可以在输入框里换') }}</div></div>
            <input v-model="prefs.model" class="input mono small-input" maxlength="100" spellcheck="false" :placeholder="defaultKey.model" />
          </div>
        </section>
        <p class="note">{{ t('偏好只存在这个浏览器里。') }}</p>
      </template>

      <Model v-else-if="tab === 'model'" />
      <ApiKeys v-else-if="tab === 'keys'" />
    </div>
  </div>
</template>

<style scoped>
.settings { height: 100%; overflow-y: auto; display: grid; grid-template-columns: 180px minmax(0, 720px); gap: 32px; padding: 28px 32px 64px; align-content: start; }
.snav { display: grid; gap: 2px; align-content: start; padding-top: 48px; }
.snav a { padding: 7px 10px; border-radius: var(--r-sm); font-size: 13.5px; color: var(--fg-2); }
.snav a:hover { background: var(--hover); color: var(--fg); text-decoration: none; }
.snav a.on { background: var(--surface-2); color: var(--fg); font-weight: 700; }
h1 { margin-bottom: 18px; }
.group { background: var(--surface); border-radius: var(--r-lg); margin-bottom: 16px; }
h2 { padding: 14px 16px 2px; font-size: 14px; line-height: 22px; }
.item { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 16px; align-items: center; padding: 12px 16px; }
.item + .item, .pw + .item, .item + .pw { border-top: 1px solid var(--line); }
.d { font-size: 12.5px; line-height: 19px; color: var(--muted); }
.pw { display: grid; gap: 12px; max-width: 420px; padding: 4px 16px 16px; }
.pw label { display: grid; gap: 6px; font-size: 12.5px; color: var(--fg-2); }
.pw .input, .small-input { height: 34px; background: var(--bg); }
.small-input { width: 200px; font-size: 12.5px; }
.pw .error { margin: 0; font-size: 13px; }
.acts { display: flex; gap: 8px; }
.note { font-size: 12px; color: var(--muted); margin: 0; }
@media (max-width: 760px) {
  .settings { grid-template-columns: 1fr; gap: 12px; padding: 16px; }
  .snav { padding-top: 0; display: flex; overflow-x: auto; }
}
</style>
