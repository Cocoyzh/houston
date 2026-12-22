<script setup lang="ts">
import { computed, nextTick, reactive, ref, watch } from 'vue'
import type { TaskEvent } from '../api'
import { clock } from '../format'
import { t } from '../i18n'
import { copy } from '../store'
import Icon from './Icon.vue'

const props = defineProps<{
  events: TaskEvent[]
  conn: 'connecting' | 'open' | 'reconnecting' | 'closed'
  modal?: boolean
}>()
const emit = defineEmits<{ expand: [] }>()

const KNOWN = new Set([
  'start', 'log', 'done', 'error', 'cancelled', 'cancel_requested', 'stale_write_rejected', 'lease_expired', 'dead',
  'checkpoint', 'resumed', 'llm_call', 'run_started', 'assistant_text', 'tool_call', 'tool_result', 'usage',
  'compaction', 'run_finished', 'turn_started', 'test_result',
])

type Category = 'all' | 'tool' | 'chat' | 'sys' | 'err'
const CAT_TYPES: Record<Exclude<Category, 'all'>, Set<string>> = {
  tool: new Set(['tool_call', 'tool_result']),
  chat: new Set(['assistant_text', 'run_finished', 'turn_started']),
  sys: new Set(['start', 'run_started', 'checkpoint', 'resumed', 'done', 'log', 'usage', 'llm_call', 'compaction', 'test_result']),
  err: new Set(['error', 'cancelled', 'cancel_requested', 'lease_expired', 'dead', 'stale_write_rejected']),
}
const CATS: [Category, string][] = [
  ['all', '全部'],
  ['chat', '对话'],
  ['tool', '工具'],
  ['sys', '系统'],
  ['err', '异常'],
]

const query = ref('')
const cat = ref<Category>('all')
const openMap = reactive<Record<number, boolean>>({})
const rawMode = reactive<Record<number, boolean>>({})

const obj = (v: unknown): Record<string, unknown> | null => (v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : null)
const oneLine = (s: string, max = 140) => {
  const flat = s.replace(/\s+/g, ' ').trim()
  return flat.length > max ? flat.slice(0, max) + '…' : flat
}

function previewOf(e: TaskEvent): string {
  if (e.message) return oneLine(e.message)
  const p = obj(e.payload)
  if (!p) return ''
  if (e.type === 'tool_call') {
    const args = obj(p.args)
    const argHint = args ? String(args.command ?? args.path ?? args.query ?? args.code ?? '') : ''
    return oneLine(`${String(p.name ?? '')}${argHint ? ` · ${argHint}` : ''}`)
  }
  if (e.type === 'tool_result') {
    const err = p.is_error ? '[err] ' : ''
    return oneLine(`${err}${String(p.preview ?? '')}`)
  }
  if (e.type === 'assistant_text') return oneLine(String(p.text ?? ''))
  if (e.type === 'run_finished') return oneLine(`${p.reason ? `[${String(p.reason)}] ` : ''}${String(p.final_text ?? '')}`)
  if (e.type === 'llm_call') return oneLine(`${String(p.model ?? '')} in=${String(p.input_tokens ?? '')} out=${String(p.output_tokens ?? '')}`)
  return oneLine(JSON.stringify(p))
}

const TEXT_KEYS = new Set(['final_text', 'text', 'preview', 'code', 'command', 'content', 'output', 'error'])

function splitPayload(e: TaskEvent): { meta: [string, string][]; texts: [string, string][]; rest: Record<string, unknown> | null } {
  const p = obj(e.payload)
  if (!p) return { meta: [], texts: [], rest: null }
  const meta: [string, string][] = []
  const texts: [string, string][] = []
  const rest: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(p)) {
    if (v === null || v === undefined || v === '') continue
    if (typeof v === 'string' && (TEXT_KEYS.has(k) || v.includes('\n') || v.length > 80)) {
      texts.push([k, v])
    } else if (typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean') {
      meta.push([k, String(v)])
    } else {
      rest[k] = v
    }
  }
  return { meta, texts, rest: Object.keys(rest).length ? rest : null }
}

function hasDetails(e: TaskEvent): boolean {
  if (e.payload !== null && e.payload !== undefined) return true
  return !!e.message && (e.message.includes('\n') || e.message.length > 100)
}

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase()
  const allowed = cat.value === 'all' ? null : CAT_TYPES[cat.value]
  return props.events.filter((e) => {
    if (allowed && !allowed.has(e.type)) return false
    if (!q) return true
    if (String(e.seq).includes(q) || e.type.toLowerCase().includes(q)) return true
    if (e.message && e.message.toLowerCase().includes(q)) return true
    if (e.payload && JSON.stringify(e.payload).toLowerCase().includes(q)) return true
    return false
  })
})

const anyOpen = computed(() => Object.values(openMap).some(Boolean))
function collapseAll() {
  for (const k of Object.keys(openMap)) delete openMap[Number(k)]
}
function toggle(e: TaskEvent) {
  if (!hasDetails(e)) return
  openMap[e.seq] = !openMap[e.seq]
}
function copyEvent(e: TaskEvent) {
  const data = e.payload !== null && e.payload !== undefined ? e.payload : { seq: e.seq, type: e.type, message: e.message }
  copy(JSON.stringify(data, null, 2))
}

const logBox = ref<HTMLElement | null>(null)
const follow = ref(true)
function onScroll() {
  const b = logBox.value
  if (b) follow.value = b.scrollHeight - b.scrollTop - b.clientHeight < 40
}
watch(
  () => props.events.length,
  () => {
    if (follow.value && !query.value && cat.value === 'all') {
      nextTick(() => logBox.value && (logBox.value.scrollTop = logBox.value.scrollHeight))
    }
  },
)
</script>

<template>
  <div :class="['ev-viewer', { modal }]">
    <div class="toolbar">
      <div class="search-wrap">
        <Icon name="search" />
        <input v-model="query" class="search" type="search" :placeholder="t('搜索事件')" :aria-label="t('搜索事件')" />
      </div>
      <div class="cats" role="tablist">
        <button v-for="[k, label] in CATS" :key="k" type="button" :class="{ on: cat === k }" @click="cat = k">{{ t(label) }}</button>
      </div>
      <span v-if="query || cat !== 'all'" class="count mono">{{ filtered.length }}/{{ events.length }}</span>
      <button v-if="anyOpen" type="button" class="tbtn" @click="collapseAll">{{ t('全部收起') }}</button>
      <button v-if="!modal" type="button" class="tbtn icon-only" :title="t('放大查看')" :aria-label="t('放大查看')" @click="emit('expand')"><Icon name="expand" /></button>
    </div>

    <div ref="logBox" class="log" @scroll="onScroll">
      <div v-for="e in filtered" :key="e.seq" :class="['ev', `t-${e.type}`, { open: openMap[e.seq], expandable: hasDetails(e) }]">
        <div class="ev-head" @click="toggle(e)">
          <span class="chev">{{ hasDetails(e) ? (openMap[e.seq] ? '▾' : '▸') : '' }}</span>
          <span class="seq">{{ e.seq }}</span>
          <span class="time">{{ clock(e.created_at) }}</span>
          <span :class="['type', { unknown: !KNOWN.has(e.type) }]">{{ e.type }}</span>
          <span class="preview">{{ previewOf(e) }}</span>
        </div>

        <div v-if="openMap[e.seq]" class="ev-body">
          <div class="body-bar">
            <span class="mono muted">attempt #{{ e.attempt }}</span>
            <span class="spacer" />
            <button v-if="e.payload" type="button" class="mbtn" @click="rawMode[e.seq] = !rawMode[e.seq]">
              {{ rawMode[e.seq] ? t('可读视图') : 'JSON' }}
            </button>
            <button type="button" class="mbtn" @click="copyEvent(e)"><Icon name="copy" />{{ t('复制') }}</button>
          </div>

          <pre v-if="rawMode[e.seq]" class="raw-json">{{ JSON.stringify(e.payload ?? e, null, 2) }}</pre>
          <template v-else>
            <pre v-if="e.message" class="text-block">{{ e.message }}</pre>
            <template v-if="e.payload">
              <div v-if="splitPayload(e).meta.length" class="meta-chips">
                <span v-for="[k, v] in splitPayload(e).meta" :key="k" class="chip-kv"><b>{{ k }}</b> {{ v }}</span>
              </div>
              <div v-for="[k, v] in splitPayload(e).texts" :key="k" class="field">
                <div class="fk">{{ k }}</div>
                <pre class="text-block">{{ v }}</pre>
              </div>
              <pre v-if="splitPayload(e).rest" class="raw-json">{{ JSON.stringify(splitPayload(e).rest, null, 2) }}</pre>
              <pre v-if="!splitPayload(e).meta.length && !splitPayload(e).texts.length && !splitPayload(e).rest" class="raw-json">{{ JSON.stringify(e.payload, null, 2) }}</pre>
            </template>
          </template>
        </div>
      </div>

      <p v-if="!events.length" class="log-empty">{{ conn === 'closed' ? t('这个任务没有事件') : t('等待事件…') }}</p>
      <p v-else-if="!filtered.length" class="log-empty">{{ t('没有匹配的事件') }}</p>
    </div>
  </div>
</template>

<style scoped>
.ev-viewer { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
.ev-viewer.modal { height: 100%; min-height: 0; }

.toolbar { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.search-wrap { position: relative; flex: 1 1 140px; min-width: 120px; }
.search-wrap .icon { position: absolute; left: 8px; top: 6px; width: 14px; height: 14px; color: var(--muted); pointer-events: none; }
.search { width: 100%; height: 26px; padding: 0 8px 0 26px; border: 0; border-radius: var(--r-sm); background: var(--bg); color: var(--fg); font: 12px var(--sans); }
.search::placeholder { color: var(--muted); }

.cats { display: flex; gap: 2px; background: var(--bg); padding: 2px; border-radius: var(--r-sm); }
.cats button { height: 22px; padding: 0 7px; border: 0; border-radius: 3px; background: none; color: var(--muted); font: 11.5px var(--sans); cursor: pointer; white-space: nowrap; }
.cats button:hover { color: var(--fg); }
.cats button.on { background: var(--surface-2); color: var(--fg); font-weight: 600; }

.count { font-size: 11.5px; color: var(--muted); white-space: nowrap; }
.tbtn { height: 26px; padding: 0 8px; border: 0; border-radius: var(--r-sm); background: var(--bg); color: var(--fg-2); font: 12px var(--sans); display: inline-flex; align-items: center; gap: 4px; cursor: pointer; white-space: nowrap; }
.tbtn:hover { background: var(--surface-2); color: var(--fg); }
.tbtn.icon-only { width: 26px; padding: 0; justify-content: center; }

.log { max-height: 52vh; overflow: auto; padding: 6px 0; background: var(--log-bg); color: var(--log-fg); border-radius: var(--r-md); font: 12px/19px var(--mono); }
.ev-viewer.modal .log { flex: 1; max-height: none; min-height: 0; }

.ev { border-bottom: 1px solid #ffffff08; }
.ev:last-child { border-bottom: 0; }
.ev-head { display: flex; align-items: baseline; gap: 8px; padding: 4px 10px; min-width: 0; }
.ev.expandable .ev-head { cursor: pointer; }
.ev.expandable .ev-head:hover { background: #ffffff0c; }
.ev.open > .ev-head { background: #ffffff12; }

.chev { width: 10px; flex: none; color: var(--log-muted); font-size: 11px; }
.seq { min-width: 28px; flex: none; text-align: right; color: var(--log-muted); font-size: 11px; }
.time { flex: none; color: var(--log-muted); font-size: 11px; }
.type { flex: none; padding: 0 5px; border-radius: 3px; background: #ffffff10; color: #8ec1ff; font-size: 11px; line-height: 17px; }
.type.unknown { color: var(--lamp-run); }
.t-error .type, .t-dead .type { background: #ff6b6b22; color: #ff8787; }
.t-error .preview { color: #ff9a89; }
.t-done .type, .t-run_finished .type { background: #3ecf6e20; color: #5ee389; }
.t-tool_call .type, .t-tool_result .type { background: #a89bff1f; color: #c4b8ff; }
.t-assistant_text .type { background: #64d2ff1f; color: #8be0ff; }
.t-cancelled .type, .t-cancel_requested .type, .t-turn_started .type, .t-lease_expired .type { background: #f0aa3c22; color: var(--lamp-run); }

.preview { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--log-fg); }

.ev-body { padding: 8px 12px 12px; background: #00000028; border-top: 1px solid var(--log-line); display: grid; gap: 8px; }
.body-bar { display: flex; align-items: center; gap: 6px; font-size: 11.5px; }
.mbtn { height: 22px; padding: 0 7px; border: 0; border-radius: 3px; background: #ffffff14; color: var(--log-fg); font: 11.5px var(--sans); display: inline-flex; align-items: center; gap: 4px; cursor: pointer; }
.mbtn:hover { background: #ffffff24; }
.mbtn .icon { width: 12px; height: 12px; }

.meta-chips { display: flex; flex-wrap: wrap; gap: 6px; }
.chip-kv { padding: 1px 7px; border-radius: 3px; background: #ffffff0e; font-size: 11.5px; color: var(--log-fg); }
.chip-kv b { color: var(--log-muted); font-weight: 400; margin-right: 4px; }

.field { display: grid; gap: 4px; }
.fk { font-size: 11px; color: var(--log-muted); }
.text-block { padding: 8px 10px; border-radius: var(--r-sm); background: #ffffff08; color: var(--log-fg); font: 12.5px/20px var(--sans); white-space: pre-wrap; word-break: break-word; max-height: 45vh; overflow: auto; }
.raw-json { padding: 8px 10px; border-radius: var(--r-sm); background: #ffffff08; color: #cfd8d2; font: 12px/18px var(--mono); white-space: pre-wrap; word-break: break-word; max-height: 45vh; overflow: auto; }
.log-empty { color: var(--log-muted); padding: 20px 12px; margin: 0; }
</style>
