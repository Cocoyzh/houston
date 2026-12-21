<script setup lang="ts">
// 右侧面板的"改动"页：范围可以切到累计或某一轮（P0.5），下载和 git apply 用累计补丁
import { computed, ref, watch } from 'vue'
import { api, type Task, type TestResult } from '../api'
import { errText, short } from '../format'
import { t } from '../i18n'
import { parseDiff } from '../parse'
import { copy } from '../store'
import DiffView from './DiffView.vue'
import Icon from './Icon.vue'
import TestBadge from './TestBadge.vue'

const props = defineProps<{ task: Task; ready: boolean }>()
/** 0 = 累计，n = 第 n 轮 */
const scope = defineModel<number>('scope', { default: 0 })

const patch = ref<string | null>(null)
const testOut = ref<string | null>(null)
const testRes = ref<TestResult | null>(null)
const loading = ref(false)
const error = ref('')
let version = 0

async function load() {
  if (!props.ready) return
  const v = ++version
  loading.value = true
  error.value = ''
  const n = scope.value
  try {
    // 第 1 轮的 turn_patch 就是它的累计补丁；累计看最近一次 attempt 的产物
    const [p, o, r] = await Promise.all([
      api.getArtifact(props.task.id, n ? 'turn_patch' : 'patch', n || undefined),
      api.getArtifact(props.task.id, 'test_output', n || undefined),
      api.getArtifact(props.task.id, 'test_result', n || undefined),
    ])
    if (v !== version) return
    patch.value = p
    testOut.value = o
    testRes.value = r ? (JSON.parse(r) as TestResult) : null
  } catch (e) {
    if (v === version) error.value = errText(e)
  } finally {
    if (v === version) loading.value = false
  }
}
watch([scope, () => props.ready, () => props.task.turn, () => props.task.finished_at], load, { immediate: true })

const files = computed(() => (patch.value ? parseDiff(patch.value) : []))
const stat = computed(() => files.value.reduce((a, f) => ({ add: a.add + f.add, del: a.del + f.del }), { add: 0, del: 0 }))

const patchUrl = computed(() => api.artifactUrl(props.task.id, 'patch'))
// 在自己电脑的仓库里应用。浏览器的登录 Cookie 带不到终端里，所以用 API Key（设置 → API Keys）
const applyCmd = computed(() => `curl -sf -H "X-API-Key: $HOUSTON_API_KEY" '${location.origin}${patchUrl.value}' | git apply`)
</script>

<template>
  <div class="changes">
    <div v-if="task.turn > 1" class="row">
      <span class="lbl">{{ t('范围') }}</span>
      <div class="seg sm" role="tablist">
        <button :class="{ on: scope === 0 }" role="tab" :aria-selected="scope === 0" @click="scope = 0">{{ t('累计') }}</button>
        <button v-for="n in task.turn" :key="n" :class="{ on: scope === n }" role="tab" :aria-selected="scope === n" @click="scope = n">{{ t('第 {n} 轮', { n }) }}</button>
      </div>
    </div>

    <p v-if="!ready" class="empty">{{ t('Agent 还在工作，这一轮结束后在这里审查改动。') }}</p>
    <p v-else-if="error" class="error">{{ error }}</p>
    <template v-else-if="!loading || patch !== null">
      <div class="row">
        <span v-if="files.length">{{ t('{n} 个文件', { n: files.length }) }} <span class="mono"><span class="add">+{{ stat.add }}</span> <span class="del">−{{ stat.del }}</span></span></span>
        <span v-else class="muted">{{ scope ? t('这一轮没有改动代码') : t('没有改动代码') }}</span>
        <TestBadge v-if="testRes || testOut" :result="testRes" :output="testOut" />
      </div>
      <div v-if="files.length || scope" class="applybar">
        <code :title="applyCmd">{{ applyCmd }}</code>
        <button class="btn small ghost" :title="t('复制 git apply 命令')" @click="copy(applyCmd, t('已复制。先在终端里设置 HOUSTON_API_KEY'))"><Icon name="copy" /></button>
        <a class="btn small" :href="patchUrl" :download="`houston-${short(task.id)}.patch`"><Icon name="download" />{{ t('下载累计补丁') }}</a>
      </div>
      <details v-if="testOut" class="testout" :open="!files.length">
        <summary>{{ t('测试输出') }}</summary>
        <pre>{{ testOut }}</pre>
      </details>
      <DiffView v-if="patch" :patch="patch" />
    </template>
  </div>
</template>

<style scoped>
.changes { display: grid; gap: 12px; grid-template-columns: minmax(0, 1fr); }
.row { display: flex; align-items: center; gap: 10px 14px; flex-wrap: wrap; font-size: 13px; }
.lbl { font-size: 12px; color: var(--muted); }
.applybar { display: flex; align-items: center; gap: 6px; padding: 6px 6px 6px 10px; background: var(--bg); border-radius: var(--r-md); }
.applybar code { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; color: var(--fg-2); }
.testout { background: var(--bg); border-radius: var(--r-md); }
.testout summary { padding: 8px 12px; cursor: pointer; font-size: 13px; }
.testout pre { margin: 0; padding: 4px 12px 12px; max-height: 40vh; overflow: auto; font-size: 12px; line-height: 19px; }
.empty { padding: 24px 0; }
</style>
