<script setup lang="ts">
import { t } from '../i18n'
import { onMounted, ref } from 'vue'
import { api, type ApiKey } from '../api'
import { errText, full } from '../format'
import { ask, copy, toast } from '../store'

const keys = ref<ApiKey[] | null>(null)
const name = ref('')
const created = ref<{ name: string; key: string } | null>(null)
const busy = ref(false)
const error = ref('')

async function run(fn: () => Promise<void>) {
  busy.value = true
  error.value = ''
  try {
    await fn()
  } catch (e) {
    error.value = errText(e)
  } finally {
    busy.value = false
  }
}
const load = () => run(async () => void (keys.value = await api.listApiKeys()))
onMounted(load)

const create = () =>
  run(async () => {
    const k = await api.createApiKey(name.value.trim())
    // 完整的 Key 只在这个响应里出现一次，只放在内存里，离开页面就没了
    created.value = { name: k.name, key: k.key }
    name.value = ''
    keys.value = await api.listApiKeys()
  })

async function revoke(k: ApiKey) {
  const yes = await ask({ title: `作废“${k.name}”？`, body: t('正在使用它的脚本会立刻失效，而且无法恢复。'), action: t('作废') })
  if (!yes) return
  await run(async () => {
    await api.revokeApiKey(k.id)
    keys.value = await api.listApiKeys()
    toast(t('已作废“{n}”', { n: k.name }))
  })
}
</script>

<template>
  <div>
        <p class="intro">{{ t('给脚本用的长期凭证，请求时放在') }} <code>X-API-Key</code> {{ t('请求头里。不能用它来管理 API Key。') }}</p>

        <form class="create" @submit.prevent="create">
          <label class="sr" for="key-name">{{ t('名称') }}</label>
          <input id="key-name" v-model="name" class="input" required maxlength="64" pattern=".*\S.*" :placeholder="t('名称，例如 my-script')" />
          <button class="btn primary" :disabled="busy || !name.trim()">{{ t('创建') }}</button>
        </form>
        <p v-if="error" class="error" role="alert">{{ error }}</p>

        <section v-if="created" class="card fresh">
          <div><b>{{ created.name }}</b> {{ t('已创建。现在就复制保存，离开页面后无法再次查看。') }}</div>
          <div class="keyrow">
            <code class="key">{{ created.key }}</code>
            <button class="btn" @click="copy(created.key)">{{ t('复制') }}</button>
            <button class="btn" @click="created = null">{{ t('我已保存') }}</button>
          </div>
        </section>

        <p v-if="keys && !keys.length" class="card empty">{{ t('还没有 API Key') }}</p>
        <div v-else-if="keys" class="card table-wrap">
          <table class="table">
            <thead><tr><th>{{ t('名称') }}</th><th>{{ t('前缀') }}</th><th>{{ t('创建时间') }}</th><th>{{ t('状态') }}</th><th /></tr></thead>
            <tbody>
              <tr v-for="k in keys" :key="k.id" :class="{ off: k.revoked_at }">
                <td>{{ k.name }}</td>
                <td class="mono">{{ k.prefix }}…</td>
                <td>{{ full(k.created_at) }}</td>
                <td>{{ k.revoked_at ? t('{t} 作废', { t: full(k.revoked_at) }) : t('有效') }}</td>
                <td class="r">
                  <button v-if="!k.revoked_at" class="btn danger" :disabled="busy" @click="revoke(k)">{{ t('作废') }}</button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
  </div>
</template>

<style scoped>
.intro { color: var(--fg-2); margin: 0 0 16px; }
.create { display: flex; gap: 8px; max-width: 480px; margin-bottom: 16px; }
.create .btn { height: 38px; }
.fresh { padding: 16px; margin-bottom: 16px; }
.keyrow { display: flex; align-items: center; gap: 8px; margin-top: 10px; flex-wrap: wrap; }
.key { padding: 6px 10px; background: var(--surface-2); border-radius: var(--r-sm); font-size: 13px; word-break: break-all; }
.off td { color: var(--muted); }
</style>
