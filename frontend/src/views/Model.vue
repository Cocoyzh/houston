<script setup lang="ts">
import { t } from '../i18n'
import { computed, nextTick, onMounted, ref } from 'vue'
import { api, type LlmKey, type LlmProvider } from '../api'
import { errText, full } from '../format'
import { ask, toast } from '../store'

const providers = ref<LlmProvider[]>([])
const keys = ref<LlmKey[] | null>(null)
const busy = ref(false)
const error = ref('')

const WAN = 10_000
// null = 表单没打开；id 为空 = 新增
const form = ref<{ id: string; name: string; provider: string; model: string; fast: string; key: string; hint: string; limit: number | '' } | null>(null)
const nameInput = ref<HTMLInputElement | null>(null)
const current = computed(() => providers.value.find((p) => p.id === form.value?.provider))
const ready = computed(() => form.value && form.value.name.trim() && form.value.model.trim() && (form.value.id || form.value.key.trim()))
const providerName = (id: string) => providers.value.find((p) => p.id === id)?.name ?? id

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
onMounted(() =>
  run(async () => {
    ;[providers.value, keys.value] = await Promise.all([api.llmProviders(), api.llmKeys()])
    if (!keys.value.length) open()
  }),
)

async function open(k?: LlmKey) {
  error.value = ''
  form.value = k
    ? { id: k.id, name: k.name, provider: k.provider, model: k.model, fast: k.fast_model ?? '', key: '', hint: k.key_hint, limit: k.max_tokens_per_task === null ? '' : k.max_tokens_per_task / WAN }
    : { id: '', name: '', provider: providers.value[0]?.id ?? '', model: '', fast: '', key: '', hint: '', limit: 500 }
  await nextTick()
  nameInput.value?.focus()
}
function close() {
  form.value = null // 没保存的 key 也一起从内存里丢掉
  error.value = ''
}
// 换厂商后，模型名和刚输入的 key 都不再适用
function changeProvider() {
  Object.assign(form.value!, { model: '', fast: '', key: '' })
}

const save = () =>
  run(async () => {
    const f = form.value!
    const body = { name: f.name.trim(), model: f.model.trim(), fast_model: f.fast.trim() || null, max_tokens_per_task: f.limit === '' ? null : Math.round(f.limit * WAN) }
    if (f.id) await api.updateLlmKey(f.id, { ...body, api_key: f.key.trim() || null })
    else await api.createLlmKey({ ...body, provider: f.provider, api_key: f.key.trim() })
    form.value = null
    toast(t('已保存“{n}”', { n: body.name }))
    keys.value = await api.llmKeys()
  })

async function remove(k: LlmKey) {
  const yes = await ask({ title: `删除“${k.name}”？`, body: t('平台会删掉这把 key。想再用的话，需要重新填写。'), action: t('删除') })
  if (!yes) return
  await run(async () => {
    await api.deleteLlmKey(k.id)
    if (form.value?.id === k.id) form.value = null
    toast(t('已删除“{n}”', { n: k.name }))
    keys.value = await api.llmKeys()
  })
}
</script>

<template>
  <div>
    <div class="intro-row">
      <p class="intro">{{ t('Houston 不提供模型。Agent 用你自己的模型账号工作，费用由厂商直接向你收取。key 加密保存，只由平台代理在请求出门时转发，不会进入沙箱。') }}</p>
      <button v-if="keys && !form" class="btn primary small" @click="open()">{{ t('添加 key') }}</button>
    </div>

    <form v-if="form" class="card" @submit.prevent="save">
      <h2>{{ form.id ? t('修改') : t('添加 key') }}</h2>
      <label>{{ t('名称') }}
        <input ref="nameInput" v-model="form.name" class="input" required maxlength="32" autocomplete="off" :placeholder="t('给自己看的，例如 个人、公司')" />
      </label>
      <label>{{ t('厂商') }}
        <span v-if="form.id" class="fixed">{{ providerName(form.provider) }}</span>
        <select v-else v-model="form.provider" class="input" @change="changeProvider">
          <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.name }}</option>
        </select>
      </label>
      <label>{{ t('厂商的 API Key') }}
        <input v-model="form.key" class="input" type="password" :required="!form.id" maxlength="520" autocomplete="off" spellcheck="false" :placeholder="form.id ? t('末四位 {h}，不换就留空', { h: form.hint }) : ''" />
        <small>{{ t('加密保存，保存后页面上不会再显示完整内容。') }}</small>
      </label>
      <label>{{ t('默认模型') }}
        <input v-model="form.model" class="input" required maxlength="100" list="models" autocomplete="off" spellcheck="false" :placeholder="current?.models[0] ? t('例如 {m}', { m: current.models[0] }) : t('填写厂商文档里的模型名')" />
      </label>
      <label>{{ t('轻量模型（可选）') }}
        <input v-model="form.fast" class="input" maxlength="100" list="models" autocomplete="off" spellcheck="false" />
        <small>{{ t('查找代码这类简单工作会用它，通常更便宜。不填就都用默认模型。') }}</small>
      </label>
      <label>{{ t('每个任务最多用多少 token（单位：万）') }}
        <input v-model.number="form.limit" class="input" type="number" min="0.0001" max="100000000" step="any" :placeholder="t('不限')" />
        <small>{{ t('用到这么多，Agent 就不能再调用模型，任务会失败。留空表示不限。') }}</small>
      </label>
      <datalist id="models"><option v-for="m in current?.models" :key="m" :value="m" /></datalist>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <div class="actions">
        <button class="btn primary" :disabled="busy || !ready">{{ t('保存') }}</button>
        <button v-if="keys?.length" type="button" class="btn" @click="close">{{ t('取消') }}</button>
      </div>
    </form>
    <p v-else-if="error" class="error" role="alert">{{ error }}</p>

    <div v-if="keys?.length" class="card table-wrap">
      <table class="table">
        <thead><tr><th>{{ t('名称') }}</th><th>{{ t('厂商') }}</th><th>{{ t('默认模型') }}</th><th>key</th><th>{{ t('上次修改') }}</th><th /></tr></thead>
        <tbody>
          <tr v-for="k in keys" :key="k.id">
            <td><b>{{ k.name }}</b></td>
            <td>{{ providerName(k.provider) }}</td>
            <td class="mono">{{ k.model }}</td>
            <td class="mono">…{{ k.key_hint }}</td>
            <td>{{ full(k.updated_at) }}</td>
            <td class="r"><span class="ops">
              <button class="btn" :disabled="busy" @click="open(k)">{{ t('修改') }}</button>
              <button class="btn danger" :disabled="busy" @click="remove(k)">{{ t('删除') }}</button>
            </span></td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<style scoped>
.intro-row { display: flex; align-items: center; gap: 12px; margin-bottom: 16px; }
.intro { flex: 1; color: var(--fg-2); margin: 0; }
form { display: grid; gap: 18px; max-width: 520px; padding: 20px; margin-bottom: 20px; }
/* 表单本身已经是浮起的卡片，里面的输入框用低一层的颜色才看得出边界 */
form .input { background: var(--bg); }
label { display: grid; gap: 6px; font-size: 13px; color: var(--fg-2); }
small { font-size: 12px; line-height: 18px; color: var(--muted); }
.fixed { font-size: 14px; color: var(--fg); }
.error { margin: 0; }
.actions, .ops { display: flex; gap: 8px; }
.ops { justify-content: flex-end; }
</style>
