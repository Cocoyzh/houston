<script setup lang="ts">
// 新建任务的输入框。只有"要做什么"是必填的，标题由前端从第一行生成。
// 仓库（连同分支、测试命令）和模型都收在底栏的小按钮里（P0.5）
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { api, type TaskCreate } from '../api'
import { errText, titleFrom } from '../format'
import { t } from '../i18n'
import { prefs } from '../prefs'
import { draft, focusComposer, llmKeys, loadLlmKeys, loadRepos, newIdempotencyKey, railRefresh, repos, taskCache } from '../store'
import Icon from './Icon.vue'
import ModelPicker from './ModelPicker.vue'
import Popover from './Popover.vue'
import RepoPicker from './RepoPicker.vue'

const props = defineProps<{ repo: string | null }>() // 列表当前筛选的仓库
const router = useRouter()
const box = ref<HTMLTextAreaElement | null>(null)
const busy = ref(false)
const error = ref('')
const repoOpen = ref(false)
const testOpen = ref(false)

// 在某个仓库下新建，默认就是给它提需求；用户自己选过的不覆盖。分支和测试命令跟着这个仓库记住的值走
let auto = ''
function applyRepo(url: string) {
  draft.repo_url = auto = url
  const r = repos.value.find((x) => x.repo_url === url)
  if (url && r) Object.assign(draft, { ref: r.last_ref ?? '', test_command: r.last_test_command ?? '' })
}
watch(() => props.repo, (r) => {
  if (draft.repo_url === '' || draft.repo_url === auto) applyRepo(r ?? '')
}, { immediate: true })

function grow() {
  const b = box.value
  if (!b) return
  b.style.height = 'auto'
  b.style.height = `${Math.min(b.scrollHeight, 320)}px`
}
function focus() {
  grow()
  box.value?.focus()
}
watch(focusComposer, focus, { flush: 'post' })
onMounted(() => (focusComposer.value ? focus() : grow()))

// 默认 key：设置里定的 > 上次用的 > 第一把。只记 id，换了账号就对不上，自然退回第一把
const LAST_KEY = 'houston.lastLlmKey'
function pickKey() {
  const keys = llmKeys.value
  if (!keys || keys.some((k) => k.id === draft.llm_key_id)) return
  const want = [prefs.keyId, localStorage.getItem(LAST_KEY)]
  const k = want.map((id) => keys.find((x) => x.id === id)).find(Boolean) ?? keys[0]
  draft.llm_key_id = k?.id ?? ''
  draft.llm_model = k && k.id === prefs.keyId ? prefs.model : ''
}
watch(llmKeys, pickKey, { immediate: true })
onMounted(loadLlmKeys)

// 内容不变就一直用同一个 key：超时后再点一次提交，后端会认出是同一个任务。改了内容就是另一个任务
let key = newIdempotencyKey()
watch(draft, () => (key = newIdempotencyKey()))

const ready = computed(() => !busy.value && !!draft.prompt.trim())
async function submit() {
  if (!ready.value) return
  busy.value = true
  error.value = ''
  try {
    // 没选 key 时用 Rove：只有演示模式允许不带 key 提交，它的沙箱里只有假 Rove，没有 Pi
    const executor_type = draft.llm_key_id ? draft.executor_type : 'rove'
    const body: TaskCreate = { title: titleFrom(draft.prompt), prompt: draft.prompt, executor_type }
    const repo = draft.repo_url.trim()
    // 空字符串不发：后端的 min_length=1 会把 "" 判成 422
    if (repo) body.repo_url = repo
    if (repo && draft.ref.trim()) body.ref = draft.ref.trim()
    if (draft.test_command.trim()) body.test_command = draft.test_command.trim()
    if (draft.llm_key_id) {
      body.llm_key_id = draft.llm_key_id
      if (draft.llm_model.trim()) body.llm_model = draft.llm_model.trim()
    }
    const task = await api.createTask(body, key)
    if (draft.llm_key_id) localStorage.setItem(LAST_KEY, draft.llm_key_id)
    taskCache.set(task.id, task)
    // 仓库、分支、测试命令、模型都留着：接着给同一个仓库提下一个需求最常见
    draft.prompt = ''
    loadRepos()
    railRefresh.value++
    await router.push(`/tasks/${task.id}`)
  } catch (e) {
    error.value = errText(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <form class="composer" @submit.prevent="submit">
    <label class="sr" for="prompt">{{ t('要 Agent 做什么') }}</label>
    <textarea id="prompt" ref="box" v-model="draft.prompt" rows="3" :placeholder="t('输入任务描述…')"
      @input="grow" @keydown.enter.meta.prevent="submit" @keydown.enter.ctrl.prevent="submit" />
    <div class="cbar">
      <RepoPicker v-model:open="repoOpen" />
      <ModelPicker v-model:agent="draft.executor_type" v-model:key-id="draft.llm_key_id" v-model:model="draft.llm_model" />
      <Popover v-model="testOpen" :width="320">
        <template #trigger>
          <button type="button" class="chip" :title="t('测试命令')" @click="testOpen = !testOpen">
            <Icon name="term" /><span :class="{ mono: draft.test_command }">{{ draft.test_command || t('不跑测试') }}</span>
          </button>
        </template>
        <label class="test">{{ t('测试命令') }}
          <input v-model="draft.test_command" class="input mono" spellcheck="false" placeholder="python -m pytest -q" @keydown.enter.prevent="testOpen = false" />
        </label>
      </Popover>
      <span class="spacer" />
      <span class="hint">{{ t('⌘ Enter 提交') }}</span>
      <button class="send" :disabled="!ready" :title="t('开始执行')" :aria-label="t('开始执行')"><Icon name="up" /></button>
    </div>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
  </form>
</template>

<style scoped>
.composer { position: relative; padding: 14px 16px 12px; background: var(--surface); border-radius: var(--r-xl); box-shadow: var(--shadow-float); }
.composer:focus-within { box-shadow: var(--shadow-float), 0 0 0 2px var(--fg-2); }
textarea { display: block; width: 100%; min-height: 72px; padding: 0; border: 0; background: none; color: var(--fg); font: 15px/25px var(--sans); resize: none; outline: 0; }
textarea::placeholder { color: var(--muted); }
.cbar { display: flex; align-items: center; gap: 6px; margin-top: 8px; min-width: 0; }
.hint { font-size: 12px; color: var(--muted); white-space: nowrap; }
.test { display: grid; gap: 6px; font-size: 12px; color: var(--muted); padding: 4px; }
.test .input { height: 30px; font-size: 12.5px; background: var(--surface-2); }
.note { margin: 4px; font-size: 11.5px; line-height: 16px; color: var(--muted); }
.error { margin: 8px 0 0; font-size: 13px; }
@media (max-width: 760px) {
  .cbar { flex-wrap: wrap; }
  .hint { display: none; }
  textarea { font-size: 16px; }
}
</style>
