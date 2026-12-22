<script setup lang="ts">
// 任务详情 = 一段对话（P0.5）。中间是按轮切开的对话，底下是追问输入框，右侧面板看改动和运行记录。
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, TERMINAL, type Task, type TaskEvent, type TestResult, type Turn } from '../api'
import ChangesPanel from '../components/ChangesPanel.vue'
import Conversation from '../components/Conversation.vue'
import FollowUp from '../components/FollowUp.vue'
import Icon from '../components/Icon.vue'
import Popover from '../components/Popover.vue'
import RecordPanel from '../components/RecordPanel.vue'
import TestBadge from '../components/TestBadge.vue'
import Track from '../components/Track.vue'
import { duration, errText, repoName, short, statusLabel } from '../format'
import { t } from '../i18n'
import { parseDiff } from '../parse'
import { markSeen, prefs } from '../prefs'
import { ask, copy, draft, eventCache, focusComposer, railRefresh, taskCache, toast } from '../store'

const props = defineProps<{ id: string }>()

const route = useRoute()
const router = useRouter()
const task = ref<Task | null>(taskCache.get(props.id) ?? null)
const turns = ref<Turn[]>([])
const loadError = ref('')
const events = ref<TaskEvent[]>([...(eventCache.get(props.id) ?? [])])
const conn = ref<'connecting' | 'open' | 'reconnecting' | 'closed'>('connecting')
const moreOpen = ref(false)

// ---- 右侧面板：开着哪一页、改动看哪个范围，都放在地址里（刷新后还在） ----
type Panel = 'diff' | 'runs'
const panel = computed<Panel | null>(() => (route.query.panel === 'diff' || route.query.panel === 'runs' ? route.query.panel : null))
const scope = computed({
  get: () => Number(route.query.scope) || 0,
  set: (n: number) => router.replace({ query: { ...route.query, scope: n ? String(n) : undefined } }),
})
const openPanel = (p: Panel | null) => router.replace({ query: { ...route.query, panel: p ?? undefined, scope: p === 'diff' ? route.query.scope : undefined } })
const togglePanel = (p: Panel) => openPanel(panel.value === p ? null : p)

const isTerminal = computed(() => !!task.value && TERMINAL.includes(task.value.status))
const running = computed(() => !!task.value && !isTerminal.value)

async function refreshTask() {
  try {
    task.value = await api.getTask(props.id)
    taskCache.set(props.id, task.value)
    loadError.value = ''
    // 不在这里关 EventSource：让服务端发完剩余事件后自己收尾（重连拿到 204），避免截掉终态之后的事件
  } catch (e) {
    loadError.value = errText(e)
  }
}
async function loadTurns() {
  try {
    turns.value = await api.listTurns(props.id)
  } catch {
    /* 拿不到就退回只用 task.prompt 画第一轮 */
  }
}

// ---- 按轮切开 ----
// 事件按 seq 排好，turn_started 之后的都属于新的一轮
const rounds = computed(() => {
  const t0 = task.value
  if (!t0) return []
  const out: { n: number; prompt: string; model: string | null; at: string; events: TaskEvent[] }[] = []
  const info = (n: number) => turns.value.find((x) => x.turn === n)
  const push = (n: number, at: string) => out.push({ n, prompt: info(n)?.prompt ?? (n === 1 ? t0.prompt : ''), model: info(n)?.llm_model ?? null, at, events: [] })
  push(1, t0.created_at)
  for (const e of events.value) {
    if (e.type === 'turn_started') push(Number((e.payload as { turn?: number } | null)?.turn) || out.length + 1, e.created_at)
    else out[out.length - 1].events.push(e)
  }
  // 刚追问、turn_started 还没从事件流里到：先把这一轮画出来
  while (out.length < t0.turn) push(out.length + 1, new Date().toISOString())
  return out
})
const gapText = (i: number) => {
  if (i === 0) return ''
  const prevEnd = rounds.value[i - 1].events.at(-1)?.created_at ?? rounds.value[i - 1].at
  const ms = Date.parse(rounds.value[i].at) - Date.parse(prevEnd)
  return ms > 10 * 60_000 ? t('{d} 后', { d: duration(prevEnd, rounds.value[i].at) }) : ''
}

// ---- 这一轮的结果卡片 ----
const result = ref<{ files: number; add: number; del: number; turnFiles: number; turnAdd: number; turnDel: number; test: TestResult | null; testOut: string | null } | null>(null)
async function loadResult() {
  const tk = task.value
  if (!tk || !isTerminal.value) return
  try {
    const [p, tp, r, o] = await Promise.all([
      api.getArtifact(tk.id, 'patch'),
      tk.turn > 1 ? api.getArtifact(tk.id, 'turn_patch', tk.turn) : Promise.resolve(null),
      api.getArtifact(tk.id, 'test_result'),
      api.getArtifact(tk.id, 'test_output'),
    ])
    const sum = (s: string | null) => {
      const f = s ? parseDiff(s) : []
      return { n: f.length, add: f.reduce((a, x) => a + x.add, 0), del: f.reduce((a, x) => a + x.del, 0) }
    }
    const all = sum(p)
    const one = tk.turn > 1 ? sum(tp) : all
    result.value = { files: all.n, add: all.add, del: all.del, turnFiles: one.n, turnAdd: one.add, turnDel: one.del, test: r ? JSON.parse(r) : null, testOut: o }
    if (atBottom.value) nextTick(toBottom)
  } catch (e) {
    toast(errText(e), true)
  }
}
watch(() => [isTerminal.value, task.value?.turn, task.value?.finished_at], () => {
  result.value = null
  if (isTerminal.value) loadResult()
})

// ---- 操作 ----
async function stop() {
  const yes = await ask({ title: t('停止这一轮？'), body: t('Agent 会停下来。已经写好的改动保留，之后可以接着说。'), action: t('停止') })
  if (!yes) return
  try {
    task.value = await api.cancelTask(props.id)
    toast(task.value.status === 'cancelled' ? t('已停止') : t('正在停止 Agent'))
  } catch (e) {
    await refreshTask() // 多半是这一轮刚好结束了
    toast(isTerminal.value ? t('这一轮已经结束了') : errText(e), true)
  }
}

/** 带着原来的内容回到新建页，改完再提交。分支也带上（P0.5 起任务记下了 ref） */
async function again() {
  moreOpen.value = false
  const tk = task.value!
  if (draft.prompt.trim() && draft.prompt !== tk.prompt) {
    const yes = await ask({ title: t('替换没提交的需求？'), body: t('输入框里还有一段没提交的内容，会被这个任务的需求覆盖。'), action: t('替换') })
    if (!yes) return
  }
  Object.assign(draft, { prompt: tk.prompt, repo_url: tk.repo_url ?? '', ref: tk.ref ?? '', test_command: tk.test_command ?? '', llm_key_id: tk.llm_key_id ?? '', llm_model: tk.llm_model ?? '' })
  await router.push('/')
  await nextTick()
  focusComposer.value++
}

async function setArchived(yes: boolean) {
  moreOpen.value = false
  try {
    task.value = yes ? await api.archiveTask(props.id) : await api.unarchiveTask(props.id)
    taskCache.set(props.id, task.value)
    railRefresh.value++
    toast(yes ? t('已归档') : t('已取消归档'))
  } catch (e) {
    toast(errText(e), true)
  }
}

async function remove() {
  moreOpen.value = false
  const yes = await ask({ title: t('删除这个任务？'), body: t('对话、改动和日志都会删掉，不能恢复。用量记录保留。'), action: t('删除') })
  if (!yes) return
  try {
    await api.deleteTask(props.id)
    taskCache.delete(props.id)
    eventCache.delete(props.id)
    railRefresh.value++
    toast(t('已删除'))
    router.replace('/')
  } catch (e) {
    toast(errText(e), true)
  }
}

// ---- 标题重命名 ----
const editingTitle = ref(false)
const titleDraft = ref('')
const titleInput = ref<HTMLInputElement | null>(null)
const savingTitle = ref(false)

async function startRename() {
  if (!task.value) return
  moreOpen.value = false
  titleDraft.value = task.value.title
  editingTitle.value = true
  await nextTick()
  titleInput.value?.focus()
  titleInput.value?.select()
}
function cancelRename() {
  editingTitle.value = false
}
async function saveRename() {
  if (!editingTitle.value || savingTitle.value || !task.value) return
  const next = titleDraft.value.trim()
  if (!next || next === task.value.title) {
    editingTitle.value = false
    return
  }
  savingTitle.value = true
  try {
    const updated = await api.updateTask(props.id, { title: next })
    task.value = updated
    taskCache.set(props.id, updated)
    railRefresh.value++
    editingTitle.value = false
  } catch (e) {
    toast(errText(e), true)
  } finally {
    savingTitle.value = false
  }
}
// 侧栏改名时同步当前详情页标题
watch(() => taskCache.get(props.id)?.title, (t0) => {
  if (t0 && task.value && task.value.title !== t0) task.value = { ...task.value, title: t0 }
})

// ---- 右侧面板拖拽调宽 ----
const resizingPanel = ref(false)
let panelStartX = 0
let panelStartW = 520
function onPanelResize(e: PointerEvent) {
  const max = Math.min(1100, Math.max(420, Math.round(window.innerWidth * 0.7)))
  prefs.panelWidth = Math.min(max, Math.max(340, Math.round(panelStartW + (panelStartX - e.clientX))))
}
function stopPanelResize() {
  if (!resizingPanel.value) return
  resizingPanel.value = false
  document.body.style.userSelect = ''
  document.body.style.cursor = ''
  window.removeEventListener('pointermove', onPanelResize)
  window.removeEventListener('pointerup', stopPanelResize)
  window.removeEventListener('pointercancel', stopPanelResize)
}
function startPanelResize(e: PointerEvent) {
  if (e.button !== 0) return
  e.preventDefault()
  try { (e.currentTarget as HTMLElement | null)?.setPointerCapture(e.pointerId) } catch { /* ignore */ }
  resizingPanel.value = true
  panelStartX = e.clientX
  panelStartW = prefs.panelWidth
  document.body.style.userSelect = 'none'
  document.body.style.cursor = 'col-resize'
  window.addEventListener('pointermove', onPanelResize)
  window.addEventListener('pointerup', stopPanelResize)
  window.addEventListener('pointercancel', stopPanelResize)
}

function onSent(tk: Task) {
  task.value = tk
  loadTurns()
  // 新的一轮从事件流里接着来：流在上一轮结束时已经关了，重新连上
  if (conn.value === 'closed') connect()
  nextTick(toBottom)
}

// 执行中的时间轴和耗时每秒走一下。耗时从提交算起，包括排队、失联和两轮之间的时间
const now = ref(Date.now())
const ticker = window.setInterval(() => running.value && (now.value = Date.now()), 1000)
const elapsed = computed(() => (void now.value, task.value ? duration(task.value.created_at, task.value.finished_at) : ''))
watch(() => task.value?.status, (_s, before) => before && railRefresh.value++)

// 看过了就不再算"等你回复"
watch(task, (tk) => tk && markSeen(tk), { immediate: true })
// 切到别的标签页时，从标题就能看出任务有没有完成
watch(task, (tk) => tk && (document.title = `${isTerminal.value ? `${statusLabel(tk.status)} · ` : ''}${tk.title} · Houston`), { immediate: true })

/** 从航迹跳到对话：找到这个时刻之前最近的一条 */
async function jump(seq: number) {
  await nextTick()
  const rows = [...(chatBox.value?.querySelectorAll<HTMLElement>('[data-seq]') ?? [])]
  const row = rows.filter((r) => Number(r.dataset.seq) <= seq).at(-1)
  if (!row) return
  row.scrollIntoView({ block: 'center', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' })
  row.classList.remove('flash')
  void row.offsetWidth // 重新触发动画
  row.classList.add('flash')
}
async function jumpTurn(turn: number) {
  await nextTick()
  const row = chatBox.value?.querySelector<HTMLElement>(`[data-turn="${turn}"]`)
  if (!row) return
  row.scrollIntoView({ block: 'start', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' })
  row.classList.remove('flash')
  void row.offsetWidth
  row.classList.add('flash')
}

// ---- 事件流 ----
// 这些事件意味着任务行可能变了（状态 / cancel_requested / turn），收到就重新拉一次任务
const STATUS_CHANGING = new Set(['start', 'cancel_requested', 'done', 'error', 'cancelled', 'stale_write_rejected', 'lease_expired', 'dead', 'turn_started'])
const STREAM_CLEARING = new Set(['assistant_text', 'tool_call', 'run_finished', 'done', 'error', 'cancelled', 'turn_started', 'start'])
let es: EventSource | null = null
let lastSeq = events.value.at(-1)?.seq ?? 0
let queue: TaskEvent[] = []
let flushTimer: number | undefined
// 临时流式增量（不落库、不进 eventCache）：收到最终 assistant_text 或终态时清空
const liveText = ref('')
const liveThinking = ref('')
const liveThinkingChars = ref(0)
const THINKING_BUF_MAX = 24_000
function clearLiveStream() {
  liveText.value = ''
  liveThinking.value = ''
  liveThinkingChars.value = 0
}

// 对话跟随最新消息；用户往上翻就停，按"回到最新"再继续
const chatBox = ref<HTMLElement | null>(null)
const atBottom = ref(true)
function toBottom() {
  if (chatBox.value) chatBox.value.scrollTop = chatBox.value.scrollHeight
}
function onChatScroll() {
  const b = chatBox.value!
  atBottom.value = b.scrollHeight - b.scrollTop - b.clientHeight < 60
}

function onEvent(ev: MessageEvent<string>) {
  const raw = JSON.parse(ev.data) as TaskEvent & { ephemeral?: boolean; delta?: string }
  if (raw.ephemeral) {
    if (raw.type === 'assistant_delta' && typeof raw.delta === 'string') {
      liveThinking.value = ''
      liveThinkingChars.value = 0
      liveText.value += raw.delta
      if (atBottom.value) nextTick(toBottom)
    } else if (raw.type === 'thinking_delta' && typeof raw.delta === 'string') {
      liveThinkingChars.value += raw.delta.length
      const next = liveThinking.value + raw.delta
      liveThinking.value = next.length > THINKING_BUF_MAX ? next.slice(-THINKING_BUF_MAX) : next
      if (atBottom.value) nextTick(toBottom)
    }
    return
  }
  const e = raw as TaskEvent
  // 防御：续传按 seq > Last-Event-ID 发，正常不会重复；万一重复也不重复显示
  if (e.seq <= lastSeq) return
  lastSeq = e.seq
  queue.push(e)
  flushTimer ??= window.setTimeout(flush, 40)
  // 是否结束以任务状态为准，不以事件类型为准：error 之后任务可能被重派（S4），流还会继续
  if (STATUS_CHANGING.has(e.type)) refreshTask()
  if (e.type === 'turn_started') loadTurns()
}

// 打开旧任务时几十条事件会连着到。攒 40 毫秒一起画，内容一次出现，不会一条条往下蹦
function flush() {
  flushTimer = undefined
  if (queue.some((e) => STREAM_CLEARING.has(e.type))) clearLiveStream()
  events.value.push(...queue)
  queue = []
  eventCache.set(props.id, [...events.value])
  if (atBottom.value) nextTick(toBottom)
}

let retryTimer: number | undefined
let backoff = 2000
let disposed = false

function connect() {
  es?.close()
  // 一个 onmessage 收全部事件：后端不写 SSE event 字段（见 backend/app/api/events.py::_format_event）
  // 首次连接 lastSeq=0 从头重放；手动重连时用 ?after=lastSeq 续传
  conn.value = 'connecting'
  es = new EventSource(api.eventsUrl(props.id, lastSeq))
  es.onopen = () => {
    conn.value = 'open'
    backoff = 2000
    // 断线期间任务可能变了（cancel_requested 等），重连成功顺便同步一次，也清掉断线时留下的错误提示
    if (lastSeq > 0) refreshTask()
  }
  es.onmessage = onEvent
  es.onerror = async () => {
    // CONNECTING：浏览器在按 retry 间隔自动重连（会带上 Last-Event-ID），不用管
    if (es?.readyState !== EventSource.CLOSED) {
      conn.value = 'reconnecting'
      return
    }
    // CLOSED 有两种来源，不能一律当"结束"：
    //   1. 服务端回 204：任务已结束且事件发完 —— 真结束
    //   2. 任何非 200：比如 API 挂了时代理（Vite / nginx）回的 502 —— 浏览器放弃重连，但任务还在跑
    // 用任务状态区分：已终态就结束，否则自己退避重连（S3-D4 实测出来的坑）
    await refreshTask()
    if (disposed) return
    if (isTerminal.value) {
      clearLiveStream()
      conn.value = 'closed'
      return
    }
    conn.value = 'reconnecting'
    retryTimer = window.setTimeout(connect, backoff)
    backoff = Math.min(backoff * 2, 30000)
  }
}

onMounted(async () => {
  toBottom()
  await Promise.all([refreshTask(), loadTurns()])
  if (disposed || !task.value) return
  connect()
  if (isTerminal.value) loadResult()
})
onUnmounted(() => {
  disposed = true
  stopPanelResize()
  clearTimeout(retryTimer)
  clearInterval(ticker)
  clearTimeout(flushTimer)
  document.title = 'Houston'
  es?.close()
})

const LAMP: Record<string, string> = { running: 'run', succeeded: 'ok', failed: 'err', dead: 'err' }
const checkpoints = computed(() => events.value.filter((e) => e.type === 'checkpoint').length)
const attempts = computed(() => new Set(events.value.filter((e) => e.type === 'start').map((e) => e.attempt)).size)
const patchUrl = computed(() => api.artifactUrl(props.id, 'patch'))
const applyCmd = computed(() => `curl -sf -H "X-API-Key: $HOUSTON_API_KEY" '${location.origin}${patchUrl.value}' | git apply`)
</script>

<template>
  <div :class="['detail', { open: panel }]" :style="{ '--panel-w': `${prefs.panelWidth}px` }">
    <div class="main">
      <header v-if="task">
        <RouterLink to="/" class="btn ghost mobile-back" :aria-label="t('返回任务列表')"><Icon name="back" /></RouterLink>
        <div class="head-l">
          <input v-if="editingTitle" ref="titleInput" v-model="titleDraft" class="title-edit" maxlength="200" :aria-label="t('重命名')"
            @keydown.enter.prevent="saveRename" @keydown.esc.prevent="cancelRename" @blur="saveRename" />
          <h1 v-else :title="task.title" @dblclick="startRename">{{ task.title }}</h1>
          <div class="meta">
            <span class="st"><span :class="['lamp', LAMP[task.status]]" />{{ task.cancel_requested && running ? t('正在停止') : statusLabel(task.status) }}</span>
            <span v-if="task.turn > 1">{{ t('第 {n} 轮', { n: task.turn }) }}</span>
            <span>{{ elapsed }}</span>
            <a v-if="task.repo_url" :href="task.repo_url" target="_blank" rel="noopener noreferrer">{{ repoName(task.repo_url) }}<span v-if="task.ref" class="mono"> {{ task.ref }}</span></a>
            <span v-if="task.archived_at">{{ t('已归档') }}</span>
            <span v-if="loadError || (conn === 'reconnecting' && running)" class="offline" role="status">{{ loadError || t('连接断开，正在重连') }}</span>
          </div>
        </div>
        <div class="head-r">
          <button :class="['btn small', { on: panel === 'diff' }]" :aria-pressed="panel === 'diff'" @click="togglePanel('diff')"><Icon name="panel" />{{ t('改动') }}</button>
          <Popover v-model="moreOpen" :width="200" class="more">
            <template #trigger><button class="btn small ghost" :aria-label="t('更多操作')" :aria-expanded="moreOpen" @click="moreOpen = !moreOpen"><Icon name="more" /></button></template>
            <button class="mi" @click="startRename">{{ t('重命名') }}</button>
            <button class="mi" @click="togglePanel('runs'); moreOpen = false">{{ t('运行记录') }}</button>
            <button class="mi" @click="again">{{ t('修改后重跑') }}</button>
            <button class="mi" @click="copy(task.id, t('已复制任务 ID')); moreOpen = false">{{ t('复制任务 ID') }} <span class="mono muted">{{ short(task.id) }}</span></button>
            <template v-if="isTerminal">
              <button v-if="!task.archived_at" class="mi" @click="setArchived(true)">{{ t('归档') }}</button>
              <button v-else class="mi" @click="setArchived(false)">{{ t('取消归档') }}</button>
              <button class="mi danger" @click="remove">{{ t('删除') }}</button>
            </template>
          </Popover>
        </div>
      </header>
      <p v-else-if="loadError" class="empty pad">{{ loadError }}</p>

      <div v-if="task" class="trackbar">
        <Track :events="events" :from="task.created_at" :to="task.finished_at" :now="now" @jump="jump" @jump-turn="jumpTurn" />
        <div class="sum">
          <span>{{ t('{n} 次执行', { n: attempts }) }}</span>
          <span>{{ t('{n} 个检查点', { n: checkpoints }) }}</span>
          <button @click="togglePanel('runs')">{{ t('运行记录') }}</button>
        </div>
      </div>

      <div v-if="task" ref="chatBox" class="scroll" @scroll.passive="onChatScroll">
        <div class="col">
          <section v-for="(r, i) in rounds" :key="r.n" :data-turn="r.n" class="round">
            <div class="label">
              <span>{{ t('你') }}</span><span v-if="rounds.length > 1">{{ t('第 {n} 轮', { n: r.n }) }}</span>
              <span v-if="r.model" class="mono">{{ r.model }}</span><span v-if="gapText(i)">{{ gapText(i) }}</span>
            </div>
            <div class="user">{{ r.prompt }}</div>
            <Conversation
              class="agent"
              :events="r.events"
              :live="i === rounds.length - 1 && task.status === 'running'"
              :streaming="i === rounds.length - 1 && task.status === 'running' ? liveText : ''"
              :thinking="i === rounds.length - 1 && task.status === 'running' ? liveThinking : ''"
              :thinking-chars="i === rounds.length - 1 && task.status === 'running' ? liveThinkingChars : 0"
            />
            <p v-if="i === rounds.length - 1 && task.status === 'pending'" class="wait">{{ t('排队中…') }}</p>
          </section>

          <!-- 这一轮结束后的下一步：去看结果 -->
          <section v-if="isTerminal && result && (result.files || result.test || result.testOut)" class="result">
            <div class="r-main">
              <div class="r-title">{{ task.turn > 1
                ? (result.turnFiles ? t('本轮改了 {n} 个文件', { n: result.turnFiles }) : t('本轮没有改动代码'))
                : (result.files ? t('改了 {n} 个文件', { n: result.files }) : t('没有改动代码')) }}</div>
              <div class="r-meta">
                <span v-if="task.turn > 1 ? result.turnFiles : result.files" class="mono"><span class="add">+{{ task.turn > 1 ? result.turnAdd : result.add }}</span> <span class="del">−{{ task.turn > 1 ? result.turnDel : result.del }}</span></span>
                <TestBadge v-if="result.test || result.testOut" :result="result.test" :output="result.testOut" />
                <span v-if="task.turn > 1 && result.files">{{ t('累计 +{a} −{d}，{n} 个文件', { a: result.add, d: result.del, n: result.files }) }}</span>
              </div>
            </div>
            <div class="r-acts">
              <button class="btn small primary" @click="router.replace({ query: { ...route.query, panel: 'diff', scope: task.turn > 1 ? String(task.turn) : undefined } })">{{ result.files ? t('审查改动') : t('查看测试输出') }}</button>
              <template v-if="result.files">
                <button class="btn small" :title="applyCmd" @click="copy(applyCmd, t('已复制'))">{{ t('复制 git apply') }}</button>
                <a class="btn small" :href="patchUrl" :download="`houston-${short(id)}.patch`">{{ t('下载补丁') }}</a>
              </template>
            </div>
          </section>
        </div>
        <button v-if="!atBottom && running" class="btn primary latest" @click="toBottom">{{ t('回到最新') }}</button>
      </div>

      <FollowUp v-if="task" :task="task" @sent="onSent" @stop="stop" @unarchive="setArchived(false)" />
    </div>

    <aside v-if="task && panel" class="panel" :aria-label="t('右侧面板')">
      <div :class="['panel-resizer', { active: resizingPanel }]" role="separator" aria-orientation="vertical" @pointerdown="startPanelResize" @dragstart.prevent @dblclick="prefs.panelWidth = 520" />
      <div class="p-head">
        <div class="seg" role="tablist">
          <button role="tab" :aria-selected="panel === 'diff'" :class="{ on: panel === 'diff' }" @click="openPanel('diff')">{{ t('改动') }}</button>
          <button role="tab" :aria-selected="panel === 'runs'" :class="{ on: panel === 'runs' }" @click="openPanel('runs')">{{ t('运行记录') }}</button>
        </div>
        <span class="spacer" />
        <button class="btn small ghost" :aria-label="t('关闭面板')" @click="openPanel(null)"><Icon name="x" /></button>
      </div>
      <div class="p-body">
        <ChangesPanel v-if="panel === 'diff'" v-model:scope="scope" :task="task" :turns="turns" :ready="isTerminal" />
        <RecordPanel v-else :task="task" :events="events" :conn="conn" />
      </div>
    </aside>
  </div>
</template>

<style scoped>
.detail { height: 100%; display: grid; grid-template-columns: minmax(0, 1fr) 0; }
.detail.open { grid-template-columns: minmax(0, 1fr) min(var(--panel-w, 520px), 70vw); }
.main { position: relative; display: flex; flex-direction: column; min-width: 0; min-height: 0; }

header { flex: none; display: flex; align-items: flex-start; gap: 16px; padding: 14px 32px 0 calc(32px + var(--side-gap, 0px)); transition: padding-left .22s cubic-bezier(.22, 1, .36, 1); }
.head-l { flex: 1; min-width: 0; }
h1 { font-size: 18px; line-height: 26px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; cursor: text; }
.title-edit { width: 100%; height: 26px; padding: 0 6px; border: 0; border-radius: var(--r-sm); background: var(--surface); color: var(--fg); font: 700 18px/26px var(--sans); box-shadow: 0 0 0 1.5px var(--fg-2); outline: 0; }
.meta { display: flex; gap: 4px 14px; flex-wrap: wrap; margin-top: 2px; font-size: 12.5px; color: var(--muted); }
.meta a { color: var(--muted); }
.st { display: inline-flex; align-items: center; gap: 6px; color: var(--fg); }
.offline { color: var(--warn-deep); }
.head-r { display: flex; gap: 6px; flex: none; padding-top: 2px; }
.btn.on { background: var(--accent); color: var(--on-accent); }
.mi { width: 100%; display: flex; justify-content: space-between; gap: 8px; padding: 7px 8px; border: 0; border-radius: var(--r-sm); background: none; color: var(--fg); font: 13px/20px var(--sans); text-align: left; cursor: pointer; }
.mi:hover { background: var(--hover); }
.mi.danger { color: var(--err); }
.more :deep(.pop) { left: auto; right: 0; padding: 6px; }

.trackbar { flex: none; display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 16px; align-items: end; padding: 12px 32px; }
.sum { display: flex; gap: 12px; font-size: 12px; color: var(--muted); white-space: nowrap; }
.sum button { padding: 0; border: 0; background: none; color: var(--fg-2); font: inherit; text-decoration: underline; text-underline-offset: 3px; text-decoration-color: var(--line-strong); cursor: pointer; }

.scroll { flex: 1; min-height: 0; overflow-y: auto; padding: 16px 32px 32px; }
.col { max-width: 760px; margin: 0 auto; display: flex; flex-direction: column; gap: 28px; }
.round { display: flex; flex-direction: column; gap: 14px; }
.label { display: flex; gap: 12px; margin: 0 0 -8px 2px; font-size: 12px; color: var(--muted); }
.user { padding: 14px 18px; background: var(--surface-2); border-radius: var(--r-lg); font-size: 15px; line-height: 25px; white-space: pre-wrap; word-break: break-word; }
.agent { padding: 0 2px; }
.wait { margin: 0; color: var(--fg-2); font-size: 13px; }
:deep(.flash) { animation: flash 1.2s ease; }
@keyframes flash { 0%, 40% { background: var(--warn-soft); } 100% { background: transparent; } }

.result { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; padding: 14px 16px; background: var(--surface); border-radius: var(--r-lg); box-shadow: var(--shadow-float); margin-top: -8px; }
.r-main { flex: 1; min-width: 220px; }
.r-title { font-weight: 700; }
.r-meta { display: flex; align-items: center; gap: 4px 14px; flex-wrap: wrap; margin-top: 2px; font-size: 12.5px; color: var(--muted); }
.r-acts { display: flex; gap: 6px; flex-wrap: wrap; }
.next { margin: -14px 0 0 2px; font-size: 12.5px; }
.latest { position: sticky; bottom: 8px; left: 50%; translate: -50% 0; }
.pad { padding: 32px; }

.panel { position: relative; display: flex; flex-direction: column; min-width: 0; min-height: 0; background: var(--surface); border-left: 1px solid var(--line); }
.panel-resizer { position: absolute; top: 0; left: -6px; bottom: 0; width: 12px; cursor: col-resize; z-index: 25; touch-action: none; }
.panel-resizer::before { content: ''; position: absolute; top: 50%; left: 5px; width: 2px; height: 28px; translate: 0 -50%; border-radius: 2px; background: var(--line-strong); opacity: .55; transition: opacity .12s; }
.panel-resizer::after { content: ''; position: absolute; top: 0; bottom: 0; left: 5px; width: 2px; background: transparent; transition: background .12s; }
.panel-resizer:hover::after, .panel-resizer.active::after { background: var(--fg-2); width: 3px; left: 4.5px; }
.panel-resizer:hover::before, .panel-resizer.active::before { opacity: 0; }
.p-head { flex: none; height: 56px; display: flex; align-items: center; gap: 8px; padding: 0 12px 0 16px; }
.p-body { flex: 1; min-height: 0; overflow-y: auto; overflow-x: hidden; padding: 4px 16px 32px; }

/* 窄屏：面板浮在对话上面 */
@media (max-width: 1100px) {
  .detail.open { grid-template-columns: minmax(0, 1fr) 0; }
  .panel { position: fixed; right: 0; top: 0; bottom: 0; width: min(520px, 92vw); z-index: 20; box-shadow: var(--shadow-pop); }
  .panel-resizer { display: none; }
}
@media (max-width: 760px) {
  header, .trackbar { padding-left: 12px; padding-right: 12px; }
  .scroll { padding: 12px 16px 24px; }
  .sum span { display: none; }
}
</style>
