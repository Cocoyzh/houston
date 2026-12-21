<script setup lang="ts">
// 右侧面板的"运行记录"页：排查问题、核对花费时才看。每次执行、用量、原始事件
import { computed, nextTick, ref, watch } from 'vue'
import type { Task, TaskEvent } from '../api'
import { clock, full, short } from '../format'
import { t } from '../i18n'
import { copy } from '../store'
import Attempts from './Attempts.vue'
import Icon from './Icon.vue'
import TaskUsage from './TaskUsage.vue'

const props = defineProps<{ task: Task; events: TaskEvent[]; conn: 'connecting' | 'open' | 'reconnecting' | 'closed' }>()

const CONN_LABEL = { connecting: '连接中', open: '实时', reconnecting: '断线重连中', closed: '已结束' }
const KNOWN = new Set(['start', 'log', 'done', 'error', 'cancelled', 'cancel_requested', 'stale_write_rejected', 'lease_expired', 'dead', 'checkpoint',
  'resumed', 'llm_call', 'run_started', 'assistant_text', 'tool_call', 'tool_result', 'usage', 'compaction', 'run_finished', 'turn_started', 'test_result'])

// 用量先入库再发事件，所以看到 llm_call 时一定查得到
const usageVersion = computed(() => props.events.filter((e) => e.type === 'llm_call').length)

// 原始事件跟随最新；往上翻就停，翻回底部再恢复
const logBox = ref<HTMLElement | null>(null)
const follow = ref(true)
function onScroll() {
  const b = logBox.value
  if (b) follow.value = b.scrollHeight - b.scrollTop - b.clientHeight < 40
}
watch(() => props.events.length, () => follow.value && nextTick(() => logBox.value && (logBox.value.scrollTop = logBox.value.scrollHeight)))
</script>

<template>
  <div class="record">
    <dl>
      <div><dt>{{ t('提交') }}</dt><dd>{{ full(task.created_at) }}</dd></div>
      <div v-if="task.finished_at"><dt>{{ t('结束') }}</dt><dd>{{ full(task.finished_at) }}</dd></div>
      <div v-if="task.commit_sha"><dt>{{ t('起始提交') }}</dt><dd class="mono">{{ task.commit_sha.slice(0, 10) }}</dd></div>
      <div v-if="task.ref"><dt>{{ t('分支') }}</dt><dd class="mono">{{ task.ref }}</dd></div>
      <div v-if="task.llm_model"><dt>{{ t('模型') }}</dt><dd class="mono">{{ task.llm_model }}</dd></div>
      <div v-if="task.test_command"><dt>{{ t('测试命令') }}</dt><dd class="mono">{{ task.test_command }}</dd></div>
      <div><dt>{{ t('任务 ID') }}</dt><dd><button class="mono" :title="t('复制完整 ID')" @click="copy(task.id)">{{ short(task.id) }}<Icon name="copy" /></button></dd></div>
      <div v-if="task.trace_url"><dt>{{ t('追踪') }}</dt><dd><a :href="task.trace_url" target="_blank" rel="noopener" :title="t('Jaeger 只把追踪存在内存里，重启后旧任务查不到')">{{ t('在 Jaeger 中打开') }}</a></dd></div>
    </dl>
    <section><h3>{{ t('每次执行') }}<span>{{ t('worker 每认领一次算一次') }}</span></h3><Attempts :events="events" /></section>
    <section><h3>{{ t('用量') }}</h3><TaskUsage :id="task.id" :refresh="usageVersion" /></section>
    <section>
      <h3>{{ t('原始事件') }}<span>{{ t('{n} 条', { n: events.length }) }}</span><span :class="['conn', conn]">{{ t(CONN_LABEL[conn]) }}</span></h3>
      <div ref="logBox" class="log" @scroll="onScroll">
        <div v-for="e in events" :key="e.seq" :class="['ev', `t-${e.type}`]">
          <span class="seq">{{ e.seq }}</span>
          <span class="time">{{ clock(e.created_at) }}</span>
          <!-- 未知类型照样显示，加个标记：新事件类型不会被静默丢掉 -->
          <span class="type" :class="{ unknown: !KNOWN.has(e.type) }">{{ e.type }}</span>
          <!-- 所有 Agent 产出的内容只用插值（自动转义），不用 v-html -->
          <span class="msg">
            {{ e.message }}
            <details v-if="e.payload" class="payload"><summary>payload</summary><pre>{{ JSON.stringify(e.payload, null, 2) }}</pre></details>
          </span>
        </div>
        <p v-if="!events.length" class="log-empty">{{ conn === 'closed' ? t('这个任务没有事件') : t('等待事件…') }}</p>
      </div>
    </section>
  </div>
</template>

<style scoped>
.record { display: grid; grid-template-columns: minmax(0, 1fr); gap: 22px; }
h3 { display: flex; align-items: baseline; gap: 10px; margin: 0 0 8px; font-size: 13.5px; }
h3 span { font-size: 12px; font-weight: 400; color: var(--muted); }
dl { margin: 0; display: flex; flex-wrap: wrap; gap: 12px 28px; }
dt { font-size: 12px; color: var(--muted); } dd { margin: 0; font-size: 13px; overflow-wrap: anywhere; }
dd a { text-decoration: underline; text-underline-offset: 3px; }
dd button { display: inline-flex; align-items: center; gap: 6px; padding: 0; border: 0; background: none; color: var(--fg); font-size: 13px; cursor: pointer; }
.conn.open { color: var(--ok); } .conn.reconnecting { color: var(--warn-deep); }
.log { max-height: 50vh; overflow: auto; padding: 8px 0; background: var(--log-bg); color: var(--log-fg); border-radius: var(--r-md); font: 12px/19px var(--mono); }
.ev { display: grid; grid-template-columns: 32px 64px 120px 1fr; gap: 8px; padding: 1px 12px; }
.ev:hover { background: #ffffff0d; }
.seq, .time { color: var(--log-muted); }
.seq { text-align: right; }
.type { color: #7cb4ff; }
.type.unknown { color: var(--lamp-run); }
.t-error .type, .t-error .msg { color: #ff6b6b; }
.t-done .type, .t-run_finished .type { color: #3ecf6e; }
.t-cancelled .type, .t-cancel_requested .type, .t-turn_started .type { color: var(--lamp-run); }
.msg { white-space: pre-wrap; word-break: break-word; min-width: 0; }
.payload summary { color: var(--log-muted); cursor: pointer; font-size: 11.5px; }
.payload pre { color: #c9c9c9; padding: 6px 0; margin: 0; }
.log-empty { color: var(--log-muted); padding: 20px 12px; margin: 0; }
</style>
