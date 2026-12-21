<script setup lang="ts">
// 追问输入框（P0.5）：任务就是一段对话，结束后接着说就开始新的一轮。
// 仓库和分支锁住（工作区就是基于它们建的），模型和测试命令可以换。运行中不能发，只能停止（排队发送已延后）
import { computed, ref, watch } from 'vue'
import { api, TERMINAL, type Task, type TurnCreate } from '../api'
import { errText, repoName } from '../format'
import { t } from '../i18n'
import { followDrafts, llmKeys, loadLlmKeys, newIdempotencyKey, railRefresh, taskCache } from '../store'
import Icon from './Icon.vue'
import ModelPicker from './ModelPicker.vue'
import Popover from './Popover.vue'

const props = defineProps<{ task: Task }>()
const emit = defineEmits<{ sent: [task: Task]; stop: []; unarchive: [] }>()

const text = computed({
  get: () => followDrafts[props.task.id] ?? '',
  set: (v) => (followDrafts[props.task.id] = v),
})
// 模型和测试命令默认沿用当前这一轮
const keyId = ref(props.task.llm_key_id ?? '')
const model = ref('')
const testCmd = ref(props.task.test_command ?? '')
const testOpen = ref(false)
watch(() => props.task.turn, () => {
  keyId.value = props.task.llm_key_id ?? ''
  model.value = ''
  testCmd.value = props.task.test_command ?? ''
})
if (!llmKeys.value) loadLlmKeys()
// 当前这一轮用的模型显示在按钮上：没换 key 时把它当默认值
const shownModel = computed({
  get: () => model.value || (keyId.value === props.task.llm_key_id ? props.task.llm_model ?? '' : ''),
  set: (v) => (model.value = v),
})

const running = computed(() => !TERMINAL.includes(props.task.status))
const archived = computed(() => !!props.task.archived_at)
const busy = ref(false)
const error = ref('')
let key = newIdempotencyKey()
watch([text, keyId, model, testCmd], () => (key = newIdempotencyKey()))

const box = ref<HTMLTextAreaElement | null>(null)
function grow() {
  const b = box.value
  if (!b) return
  b.style.height = 'auto'
  b.style.height = `${Math.min(b.scrollHeight, 200)}px`
}

async function send() {
  if (busy.value || running.value || archived.value || !text.value.trim()) return
  busy.value = true
  error.value = ''
  try {
    const body: TurnCreate = { prompt: text.value }
    if (keyId.value && keyId.value !== props.task.llm_key_id) body.llm_key_id = keyId.value
    if (model.value.trim() && model.value.trim() !== props.task.llm_model) body.llm_model = model.value.trim()
    const cmd = testCmd.value.trim()
    if (cmd !== (props.task.test_command ?? '')) body.test_command = cmd || null
    const task = await api.createTurn(props.task.id, body, key)
    taskCache.set(task.id, task)
    text.value = ''
    grow()
    railRefresh.value++
    emit('sent', task)
  } catch (e) {
    error.value = errText(e)
  } finally {
    busy.value = false
  }
}
const placeholder = computed(() => {
  if (archived.value) return t('任务已归档，不能再继续对话')
  if (running.value) return t('Agent 正在第 {n} 轮工作，这一轮结束后可以接着说', { n: props.task.turn })
  return t('接着说，比如：再补一个边界情况的测试')
})
</script>

<template>
  <div class="dock">
    <form class="composer" @submit.prevent="send">
      <textarea ref="box" v-model="text" rows="1" :disabled="running || archived" :placeholder="placeholder" :aria-label="t('接着说')"
        @input="grow" @keydown.enter.meta.prevent="send" @keydown.enter.ctrl.prevent="send" />
      <div class="cbar">
        <span class="chip locked" :title="t('仓库和分支在会话里固定：工作区就是基于它们建的')"><Icon name="lock" />
          <span>{{ task.repo_url ? repoName(task.repo_url) : t('无仓库') }}</span><span v-if="task.repo_url" class="mono">{{ task.ref || t('默认分支') }}</span>
        </span>
        <template v-if="running || archived">
          <span class="chip locked"><Icon name="model" /><span>Rove<template v-if="task.llm_model"> · {{ task.llm_model }}</template></span></span>
        </template>
        <template v-else>
          <ModelPicker v-model:key-id="keyId" v-model:model="shownModel" up />
          <Popover v-model="testOpen" up :width="320">
            <template #trigger>
              <button type="button" class="chip" :title="t('测试命令：默认沿用上一轮')" @click="testOpen = !testOpen">
                <Icon name="term" /><span :class="{ mono: testCmd }">{{ testCmd || t('不跑测试') }}</span>
              </button>
            </template>
            <label class="test">{{ t('这一轮的测试命令') }}
              <input v-model="testCmd" class="input mono" spellcheck="false" :placeholder="t('留空表示这一轮不跑测试')" @keydown.enter.prevent="testOpen = false" />
            </label>
          </Popover>
        </template>
        <span class="spacer" />
        <span class="hint">{{ running ? t('关掉页面也会继续') : archived ? '' : t('⌘ Enter 发送') }}</span>
        <button v-if="archived" type="button" class="btn small" @click="emit('unarchive')">{{ t('取消归档') }}</button>
        <button v-else-if="running" type="button" class="send stop" :disabled="task.cancel_requested" :title="t('停止这一轮')" :aria-label="t('停止这一轮')" @click="emit('stop')"><svg width="11" height="11" viewBox="0 0 12 12" fill="currentColor"><rect x="1" y="1" width="10" height="10" rx="1" /></svg></button>
        <button v-else class="send" :disabled="busy || !text.trim()" :title="t('发送')" :aria-label="t('发送')"><Icon name="up" /></button>
      </div>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
    </form>
  </div>
</template>

<style scoped>
.dock { padding: 8px 32px 20px; background: var(--bg); }
.composer { max-width: 760px; margin: 0 auto; padding: 14px 16px 12px; background: var(--surface); border-radius: var(--r-xl); box-shadow: var(--shadow-float); }
.composer:focus-within { box-shadow: var(--shadow-float), 0 0 0 2px var(--fg-2); }
textarea { display: block; width: 100%; min-height: 26px; padding: 0; border: 0; background: none; color: var(--fg); font: 14.5px/24px var(--sans); resize: none; outline: 0; }
textarea:disabled { cursor: not-allowed; }
.cbar { display: flex; align-items: center; gap: 6px; margin-top: 8px; min-width: 0; }
.hint { font-size: 12px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
.test { display: grid; gap: 6px; font-size: 12px; color: var(--muted); padding: 4px; }
.test .input { height: 30px; font-size: 12.5px; background: var(--surface-2); }
.error { margin: 8px 0 0; font-size: 13px; }
@media (max-width: 760px) { .dock { padding: 8px 12px 12px; } .hint { display: none; } textarea { font-size: 16px; } }
</style>
