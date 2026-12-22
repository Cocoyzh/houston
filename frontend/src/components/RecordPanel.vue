<script setup lang="ts">
// 右侧面板的"运行记录"页：排查问题、核对花费时才看。每次执行、用量、原始事件
import { computed, ref, watch } from 'vue'
import type { Task, TaskEvent } from '../api'
import { full, short } from '../format'
import { t } from '../i18n'
import { copy } from '../store'
import Attempts from './Attempts.vue'
import Icon from './Icon.vue'
import RawEvents from './RawEvents.vue'
import TaskUsage from './TaskUsage.vue'

const props = defineProps<{ task: Task; events: TaskEvent[]; conn: 'connecting' | 'open' | 'reconnecting' | 'closed' }>()

const CONN_LABEL = { connecting: '连接中', open: '实时', reconnecting: '断线重连中', closed: '已结束' }

// 用量先入库再发事件，所以看到 llm_call 时一定查得到
const usageVersion = computed(() => props.events.filter((e) => e.type === 'llm_call').length)

const modalEl = ref<HTMLDialogElement | null>(null)
const expanded = ref(false)
watch(expanded, (yes) => (yes ? modalEl.value?.showModal() : modalEl.value?.close()))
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
      <div v-if="task.trace_url"><dt>{{ t('追踪') }}</dt><dd><a :href="task.trace_url" target="_blank" rel="noopener">{{ t('在 Jaeger 中打开') }}</a></dd></div>
    </dl>
    <section><h3>{{ t('每次执行') }}</h3><Attempts :events="events" /></section>
    <section><h3>{{ t('用量') }}</h3><TaskUsage :id="task.id" :refresh="usageVersion" /></section>
    <section>
      <h3>{{ t('原始事件') }}<span>{{ t('{n} 条', { n: events.length }) }}</span><span :class="['conn', conn]">{{ t(CONN_LABEL[conn]) }}</span></h3>
      <RawEvents :events="events" :conn="conn" @expand="expanded = true" />
    </section>

    <dialog ref="modalEl" class="ev-modal" @cancel.prevent="expanded = false" @click.self="expanded = false">
      <div v-if="expanded" class="ev-modal-inner">
        <div class="ev-modal-head">
          <h2>{{ t('原始事件') }}</h2>
          <span class="muted">{{ t('{n} 条', { n: events.length }) }}</span>
          <span :class="['conn', conn]">{{ t(CONN_LABEL[conn]) }}</span>
          <span class="spacer" />
          <button type="button" class="btn small ghost" :aria-label="t('关闭')" @click="expanded = false"><Icon name="x" /></button>
        </div>
        <RawEvents :events="events" :conn="conn" modal />
      </div>
    </dialog>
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

.ev-modal { width: min(1040px, 94vw); height: min(86vh, 900px); padding: 0; border: 0; border-radius: var(--r-lg); background: var(--surface); color: var(--fg); box-shadow: var(--shadow-pop); overflow: hidden; }
.ev-modal::backdrop { background: #00000080; }
.ev-modal-inner { height: 100%; display: flex; flex-direction: column; gap: 10px; padding: 14px 16px 16px; }
.ev-modal-head { display: flex; align-items: center; gap: 10px; flex: none; font-size: 13px; }
.ev-modal-head h2 { font-size: 15px; }
</style>
