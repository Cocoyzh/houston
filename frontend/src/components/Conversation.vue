<script setup lang="ts">
// 用户视角的对话视图：同一份 task_events，按"Agent 说了什么、做了哪些操作、结果如何"重新组织。
// 多轮时详情页按轮切开，每一轮一个 Conversation，用户那句话由详情页画。
// 原始事件（seq / type / payload）在右侧面板的"运行记录"里，给排查问题用。
import { computed, reactive, ref } from 'vue'
import type { TaskEvent } from '../api'
import { t } from '../i18n'
import Icon from './Icon.vue'
import Markdown from './Markdown.vue'

const props = defineProps<{ events: TaskEvent[]; live: boolean; streaming?: string; thinking?: string; thinkingChars?: number }>()
const thinkingOpen = ref(false)
const thinkingTail = computed(() => {
  const s = (props.thinking ?? '').trim()
  if (!s) return ''
  const tail = s.length > 260 ? `…${s.slice(-260)}` : s
  return tail.replace(/\s+/g, ' ')
})

type Tone = 'muted' | 'ok' | 'warn' | 'err'
type ToolIcon = 'term' | 'file' | 'edit' | 'search' | 'code' | 'tasks' | 'model'

interface Step {
  id: string
  tool: string
  icon: ToolIcon
  label: string
  detail: string
  state: 'running' | 'ok' | 'err'
  durationMs: number | null
  args: unknown
  result: string | null
}
type Item =
  | { kind: 'system'; key: string; text: string; tone: Tone }
  | { kind: 'agent'; key: string; text: string }
  | { kind: 'tools'; key: string; steps: Step[] }
  | { kind: 'final'; key: string; text: string; ok: boolean; reason: string }
  | { kind: 'error'; key: string; text: string; detail: string }

type P = Record<string, unknown>
const obj = (v: unknown): P => (v && typeof v === 'object' ? (v as P) : {})
const str = (v: unknown) => (typeof v === 'string' ? v : '')
const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : null)
const rel = (p: unknown) => str(p).replace(/^\/workspace\/?/, '') || t('工作区')
const firstLine = (s: string, n = 96) => {
  const l = s.trim().split('\n')[0]
  return l.length > n ? l.slice(0, n) + '…' : l
}

// 工具名 → 图标 + 中文一句话。认不出的工具照样显示，不会丢
function describe(name: string, args: P): { icon: ToolIcon; label: string; detail: string } {
  switch (name) {
    case 'bash': return { icon: 'term', label: t('运行命令'), detail: firstLine(str(args.command)) }
    case 'read_file':
    case 'read': return { icon: 'file', label: t('读取'), detail: rel(args.path) }
    case 'edit_file':
    case 'edit': return { icon: 'edit', label: t('修改'), detail: rel(args.path) }
    case 'write_file':
    case 'write': return { icon: 'file', label: t('写入'), detail: rel(args.path) }
    case 'grep': return { icon: 'search', label: t('搜索'), detail: [str(args.pattern), args.path ? rel(args.path) : ''].filter(Boolean).join(' · ') }
    case 'find': return { icon: 'search', label: t('查找'), detail: [str(args.pattern), args.path ? rel(args.path) : ''].filter(Boolean).join(' · ') }
    case 'ls': return { icon: 'search', label: t('列目录'), detail: rel(args.path) }
    case 'execute_python': return { icon: 'code', label: t('执行 Python'), detail: firstLine(str(args.code)) }
    case 'todo': {
      const items = Array.isArray(args.items) ? (args.items as P[]) : []
      const done = items.filter((i) => ['done', 'completed'].includes(str(i.status))).length
      const cur = items.find((i) => str(i.status) === 'in_progress')
      return { icon: 'tasks', label: t('更新计划'), detail: `${t('{a}/{b} 完成', { a: done, b: items.length })}${cur ? ` · ${t('正在：')}${str(cur.text)}` : ''}` }
    }
    case 'memory_store': return { icon: 'model', label: t('记住'), detail: str(args.key) }
    case 'memory_recall': return { icon: 'search', label: t('回忆'), detail: str(args.query) }
    case 'memory_update': return { icon: 'model', label: t('更新工作记忆'), detail: firstLine(str(args.goal) || str(args.finding)) }
    default: return { icon: 'model', label: t('调用 {name}', { name }), detail: '' }
  }
}

const SYSTEM: Record<string, (e: TaskEvent, p: P) => { text: string; tone: Tone } | null> = {
  start: (e) => ({ text: e.attempt > 1 ? t('第 {n} 次执行', { n: e.attempt }) : t('开始执行'), tone: 'muted' }),
  run_started: (_e, p) => ({ text: p.model ? t('使用模型 {m}', { m: str(p.model) }) : t('Agent 启动'), tone: 'muted' }),
  turn_started: () => null, // 详情页按轮切开，用户那句话就是分隔
  test_result: () => null, // 在结果卡片里
  // 一切正常的收尾日志不显示：补丁和测试结果在下面的卡片里，原文在"原始事件"里
  log: (e) => (/^\[artifacts\]|^\[turn\]|^\[venv\]|^\[env\]|^\[workspace\]|^\[tests\] exited with code 0$|^\[checkpoint\] 从 attempt/.test(e.message ?? '') ? null : { text: e.message ?? '', tone: 'muted' }),
  usage: () => null, // 在"运行记录"里看
  llm_call: () => null,
  checkpoint: () => null, // 画在航迹上
  resumed: (e) => ({ text: e.message ?? t('从检查点恢复'), tone: 'muted' }),
  lease_expired: () => ({ text: t('执行它的 worker 失联了，任务重新排队，稍后从检查点继续'), tone: 'warn' }),
  dead: (e) => ({ text: e.message ?? t('多次失联，不再重试'), tone: 'err' }),
  done: () => null, // 结果卡片说明了一切
  cancel_requested: () => ({ text: t('收到停止请求，正在停止沙箱…'), tone: 'warn' }),
  cancelled: () => ({ text: t('已停止'), tone: 'warn' }),
  stale_write_rejected: () => ({ text: t('失联的 worker 又写来旧结果，已忽略'), tone: 'warn' }),
}

const items = computed<Item[]>(() => {
  const out: Item[] = []
  const byCall = new Map<string, Step>()
  let group: Extract<Item, { kind: 'tools' }> | null = null

  for (const e of props.events) {
    const p = obj(e.payload)
    if (e.type === 'tool_call') {
      if (!group) {
        group = { kind: 'tools', key: `g${e.seq}`, steps: [] }
        out.push(group)
      }
      const tool = str(p.name)
      const d = describe(tool, obj(p.args))
      const step: Step = { id: str(p.call_id) || `s${e.seq}`, tool, ...d, state: 'running', durationMs: null, args: p.args, result: null }
      byCall.set(step.id, step)
      group.steps.push(step)
      continue
    }
    if (e.type === 'tool_result') {
      const step = byCall.get(str(p.call_id))
      if (step) {
        step.state = p.is_error ? 'err' : 'ok'
        step.durationMs = num(p.duration_ms)
        step.result = str(p.preview) || null
      }
      continue
    }
    group = null // 工具调用之外的任何事件都把一组操作截断
    if (e.type === 'assistant_text') {
      out.push({ kind: 'agent', key: `a${e.seq}`, text: str(p.text) || e.message || '' })
    } else if (e.type === 'run_finished') {
      const text = str(p.final_text)
      // 最终报告通常就是最后一段 assistant_text，避免重复显示
      const last = out[out.length - 1]
      if (last?.kind === 'agent' && last.text.trim() === text.trim()) out.pop()
      if (text) out.push({ kind: 'final', key: `f${e.seq}`, text, ok: str(p.reason) === 'completed', reason: str(p.reason) })
    } else if (e.type === 'error') {
      const kind = [str(p.kind), str(p.reason)].filter(Boolean).join(' / ')
      out.push({ kind: 'error', key: `e${e.seq}`, text: e.message ?? t('执行失败'), detail: kind })
    } else {
      // 返回 null 表示故意不显示；只有不认识的类型才原样列出来，不能用 ?? 把两者混在一起
      const known = SYSTEM[e.type]
      const s = known ? known(e, p) : { text: `${e.type}${e.message ? `：${e.message}` : ''}`, tone: 'muted' as Tone }
      if (s) out.push({ kind: 'system', key: `s${e.seq}`, ...s })
    }
  }
  return out
})

// 操作组默认折叠成一行摘要；正在跑的最后一组展开
const open = reactive<Record<string, boolean>>({})
const expanded = (it: Item, idx: number) => open[it.key] ?? (props.live && idx === items.value.length - 1)
const stepOpen = reactive<Record<string, boolean>>({})

function summary(steps: Step[]) {
  const running = [...steps].reverse().find((s) => s.state === 'running')
  if (running) return `${t('正在：')}${running.label}${running.detail ? ` ${running.detail}` : ''}`
  const counts = new Map<string, number>()
  for (const s of steps) {
    const k = [t('读取'), t('修改'), t('写入')].includes(s.label) ? `${s.label} ${s.detail}` : s.label
    counts.set(k, (counts.get(k) ?? 0) + 1)
  }
  return [...counts].slice(0, 4).map(([k, n]) => (n > 1 ? `${k} ×${n}` : k)).join(t('、')) + (counts.size > 4 ? ' …' : '')
}

function fmtMs(ms: number | null): string {
  if (ms === null || ms < 0) return ''
  if (ms < 1000) return `${Math.round(ms)}ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(ms < 10_000 ? 1 : 0)}s`
  const m = Math.floor(ms / 60_000)
  const s = Math.round((ms % 60_000) / 1000)
  return s ? `${m}m ${s}s` : `${m}m`
}

function groupDuration(steps: Step[]): string {
  if (steps.some((s) => s.state === 'running')) return ''
  let sum = 0
  let has = false
  for (const s of steps) {
    if (s.durationMs !== null) {
      sum += s.durationMs
      has = true
    }
  }
  return has ? fmtMs(sum) : ''
}

type BodyBlock =
  | { kind: 'code'; label: string; text: string }
  | { kind: 'diff'; path: string; oldText: string; newText: string }
  | { kind: 'meta'; label: string; text: string }

function stepBody(s: Step): BodyBlock {
  const a = obj(s.args)
  if (s.tool === 'bash' && str(a.command)) {
    return { kind: 'code', label: t('命令'), text: `$ ${str(a.command).trim()}` }
  }
  if (s.tool === 'execute_python' && str(a.code)) {
    return { kind: 'code', label: t('代码'), text: str(a.code) }
  }
  if (s.tool === 'edit' || s.tool === 'edit_file') {
    const oldText = str(a.oldText) || str(a.old_string)
    const newText = str(a.newText) || str(a.new_string)
    if (oldText || newText) return { kind: 'diff', path: rel(a.path), oldText, newText }
  }
  if ((s.tool === 'write' || s.tool === 'write_file') && str(a.content)) {
    const raw = str(a.content)
    const text = raw.length > 4000 ? `${raw.slice(0, 4000)}\n…` : raw
    return { kind: 'code', label: `${t('内容')} · ${rel(a.path)}`, text }
  }
  if (s.tool === 'read' || s.tool === 'read_file') {
    const offset = num(a.offset)
    const limit = num(a.limit)
    const range = offset !== null || limit !== null
      ? ` (${offset ?? 1}${limit ? `–${(offset ?? 1) + limit - 1}` : '+'})`
      : ''
    return { kind: 'meta', label: t('文件'), text: `${rel(a.path)}${range}` }
  }
  return { kind: 'code', label: t('参数'), text: JSON.stringify(s.args, null, 2) }
}

// 航迹上的检查点靠它找到对话里的位置；key 的第一个字符是种类，后面是事件序号
const seqOf = (it: Item) => it.key.slice(1)
</script>

<template>
  <div class="conv">
    <template v-for="(it, idx) in items" :key="it.key">
      <div v-if="it.kind === 'system'" :class="['sys', it.tone]" :data-seq="seqOf(it)">
        <span class="sys-dot" aria-hidden="true" />
        <span>{{ it.text }}</span>
      </div>

      <Markdown v-else-if="it.kind === 'agent'" class="say" :data-seq="seqOf(it)" :text="it.text" />

      <div
        v-else-if="it.kind === 'tools'"
        :class="['tools', { active: it.steps.some((s) => s.state === 'running'), haserr: it.steps.some((s) => s.state === 'err') }]"
        :data-seq="seqOf(it)"
      >
        <button class="tools-head" :aria-expanded="expanded(it, idx)" @click="open[it.key] = !expanded(it, idx)">
          <span v-if="it.steps.some((s) => s.state === 'running')" class="badge run" aria-hidden="true"><span class="lamp run" /></span>
          <span v-else-if="it.steps.some((s) => s.state === 'err')" class="badge err" aria-hidden="true">✗</span>
          <span v-else class="badge ok" aria-hidden="true">✓</span>

          <span class="tools-title">{{ it.steps.length > 1 ? t('{n} 个操作', { n: it.steps.length }) : it.steps[0].label }}</span>
          <span class="sum">{{ it.steps.length > 1 ? summary(it.steps) : it.steps[0].detail }}</span>
          <span v-if="it.steps.some((s) => s.state === 'err')" class="fail">{{ t('{n} 个失败', { n: it.steps.filter((s) => s.state === 'err').length }) }}</span>
          <span v-if="groupDuration(it.steps)" class="dur mono">{{ groupDuration(it.steps) }}</span>
          <Icon name="chev" :class="['chev', { up: expanded(it, idx) }]" />
        </button>

        <div v-if="expanded(it, idx)" class="steps">
          <div v-for="s in it.steps" :key="s.id" :class="['step', s.state, { open: stepOpen[s.id] }]">
            <button class="step-row" :aria-expanded="!!stepOpen[s.id]" @click="stepOpen[s.id] = !stepOpen[s.id]">
              <span :class="['mark', s.state]" aria-hidden="true">{{ s.state === 'ok' ? '✓' : s.state === 'err' ? '✗' : '' }}</span>
              <span class="ticon" aria-hidden="true"><Icon :name="s.icon" /></span>
              <span class="label">{{ s.label }}</span>
              <span class="detail mono" :title="s.detail">{{ s.detail }}</span>
              <span v-if="s.durationMs !== null" class="dur mono">{{ fmtMs(s.durationMs) }}</span>
              <Icon name="chev" :class="['step-chev', { up: stepOpen[s.id] }]" />
            </button>

            <div v-if="stepOpen[s.id]" class="step-body">
              <template v-for="(block, bi) in [stepBody(s)]" :key="bi">
                <div v-if="block.kind === 'meta'" class="meta-bar">
                  <span class="block-label">{{ block.label }}</span>
                  <span class="mono">{{ block.text }}</span>
                </div>
                <div v-else-if="block.kind === 'diff'" class="code-box">
                  <div class="code-head">
                    <span>{{ t('改动') }}</span>
                    <span class="mono">{{ block.path }}</span>
                  </div>
                  <pre v-if="block.oldText" class="diff-del">{{ block.oldText }}</pre>
                  <pre v-if="block.newText" class="diff-add">{{ block.newText }}</pre>
                </div>
                <div v-else class="code-box">
                  <div class="code-head"><span>{{ block.label }}</span></div>
                  <pre>{{ block.text }}</pre>
                </div>
              </template>

              <div v-if="s.result" class="code-box">
                <div class="code-head"><span>{{ t('输出') }}</span></div>
                <pre :class="{ errtxt: s.state === 'err' }">{{ s.result }}</pre>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div v-else-if="it.kind === 'final'" :class="['final', { warn: !it.ok }]" :data-seq="seqOf(it)">
        <div v-if="!it.ok" class="final-head">{{ t('Agent 没有正常结束') }}<span class="small">（{{ it.reason }}）</span></div>
        <Markdown class="say" :text="it.text" />
      </div>

      <div v-else-if="it.kind === 'error'" class="errcard" :data-seq="seqOf(it)">
        <div class="final-head">{{ t('执行失败') }}<span v-if="it.detail" class="small">（{{ it.detail }}）</span></div>
        <div class="text">{{ it.text }}</div>
      </div>
    </template>

    <div v-if="live && thinking && !streaming" class="thinking-live">
      <button type="button" class="thinking-head" :aria-expanded="thinkingOpen" @click="thinkingOpen = !thinkingOpen">
        <span class="badge run" aria-hidden="true"><span class="lamp run" /></span>
        <span class="tools-title">{{ t('正在深度思考…') }}</span>
        <span class="dur mono">{{ t('{n} 字', { n: thinkingChars || thinking.length }) }}</span>
        <Icon name="chev" :class="['chev', { up: thinkingOpen }]" />
      </button>
      <div v-if="!thinkingOpen" class="thinking-tail">{{ thinkingTail }}</div>
      <pre v-else class="thinking-full">{{ thinking }}</pre>
    </div>

    <div v-if="live && streaming" class="streaming-wrap">
      <Markdown class="say streaming" :text="streaming" />
      <span class="stream-caret" aria-hidden="true" />
    </div>
    <div v-if="live && (!thinking || streaming)" class="working">
      <span class="lamp run" />
      <span>{{ streaming ? t('正在输出…') : t('Agent 正在工作…') }}</span>
    </div>
  </div>
</template>

<style scoped>
.conv { display: grid; grid-template-columns: minmax(0, 1fr); gap: 14px; }
.say { font-size: 15px; line-height: 27px; }
.errcard .text { white-space: pre-wrap; word-break: break-word; }

.sys { display: inline-flex; align-items: center; gap: 8px; font-size: 12.5px; line-height: 18px; color: var(--muted); }
.sys-dot { width: 5px; height: 5px; flex: none; background: var(--line-strong); border-radius: 1px; }
.sys.ok { color: var(--ok); } .sys.ok .sys-dot { background: var(--lamp-ok); }
.sys.warn { color: var(--warn-deep); } .sys.warn .sys-dot { background: var(--lamp-run); }
.sys.err { color: var(--err); } .sys.err .sys-dot { background: var(--lamp-err); }

/* 执行过程块：贴合控制台灰绿体系的柔和浅卡片，状态只靠左侧微条和徽章表达 */
.tools { background: var(--surface); border: 1px solid var(--line); border-radius: var(--r-md); overflow: hidden; transition: border-color .15s; }
.tools.active { border-color: color-mix(in srgb, var(--lamp-run) 48%, var(--line)); }
.tools.haserr:not(.active) { border-color: color-mix(in srgb, var(--lamp-err) 38%, var(--line)); }

.tools-head { width: 100%; display: flex; align-items: center; gap: 8px; min-width: 0; padding: 9px 12px; border: 0; background: transparent; color: var(--fg); font: 13px/20px var(--sans); text-align: left; cursor: pointer; transition: background .12s; }
.tools-head:hover { background: var(--hover); }

.badge { width: 18px; height: 18px; border-radius: var(--r-sm); display: grid; place-items: center; flex: none; font-size: 11px; font-weight: 700; }
.badge.ok { background: var(--ok-soft); color: var(--ok); }
.badge.err { background: var(--err-soft); color: var(--err); }
.badge.run { background: var(--warn-soft); }

.tools-title { flex: none; font-weight: 600; color: var(--fg); }
.sum { flex: 1; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; font-size: 12.5px; }
.fail { flex: none; padding: 1px 6px; border-radius: var(--r-sm); background: var(--err-soft); color: var(--err); font-size: 11.5px; line-height: 17px; font-weight: 600; white-space: nowrap; }
.dur { flex: none; font-size: 11.5px; color: var(--muted); white-space: nowrap; }
.chev { width: 14px; height: 14px; flex: none; color: var(--muted); transition: rotate .18s ease; }
.chev.up { rotate: 180deg; }

.steps { border-top: 1px solid var(--line); padding: 4px 6px 6px; display: grid; gap: 2px; background: color-mix(in srgb, var(--bg) 38%, var(--surface)); }
.step { border-radius: var(--r-sm); }
.step.open { background: var(--surface); box-shadow: inset 0 0 0 1px var(--line); }

.step-row { width: 100%; display: flex; align-items: center; gap: 7px; min-width: 0; padding: 5px 8px; border: 0; border-radius: var(--r-sm); background: none; color: var(--fg); font: 12.5px/20px var(--sans); text-align: left; cursor: pointer; transition: background .1s; }
.step-row:hover { background: var(--hover); }
.step.running .step-row { background: color-mix(in srgb, var(--warn-soft) 45%, transparent); }

.mark { width: 13px; flex: none; display: inline-grid; place-items: center; color: var(--lamp-ok); font-size: 11.5px; font-weight: 700; }
.mark.err { color: var(--err); }
.mark.running::before { content: ''; display: inline-block; width: 7px; height: 7px; border-radius: 1px; background: var(--lamp-run); animation: blink 1.2s steps(2, jump-none) infinite; }

.ticon { display: inline-grid; place-items: center; color: var(--muted); flex: none; }
.ticon .icon { width: 13.5px; height: 13.5px; }
.label { flex: none; color: var(--fg-2); font-weight: 500; }
.detail { flex: 1; color: var(--muted); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
.step-chev { width: 12px; height: 12px; flex: none; color: var(--muted); opacity: 0; transition: opacity .12s, rotate .18s ease; }
.step-row:hover .step-chev, .step.open .step-chev { opacity: 1; }
.step-chev.up { rotate: 180deg; }

.step-body { padding: 4px 10px 10px 30px; display: grid; gap: 8px; }
.meta-bar { display: flex; align-items: baseline; gap: 8px; padding: 5px 9px; border-radius: var(--r-sm); background: var(--surface-2); font-size: 12px; color: var(--fg-2); min-width: 0; overflow-wrap: anywhere; }
.block-label { flex: none; font-size: 11px; color: var(--muted); font-weight: 600; }

.code-box { border-radius: var(--r-sm); background: var(--log-bg); border: 1px solid var(--log-line); overflow: hidden; }
.code-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 4px 10px; border-bottom: 1px solid var(--log-line); font-size: 11px; line-height: 16px; color: var(--log-muted); }
.code-head .mono { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.code-box pre { padding: 8px 11px; background: transparent; color: var(--log-fg); font-size: 12px; line-height: 18.5px; max-height: 260px; overflow: auto; }
.diff-del { color: #ffaba0 !important; background: rgba(207, 70, 54, .14) !important; border-bottom: 1px solid var(--log-line); }
.diff-add { color: #9ce6b6 !important; background: rgba(47, 154, 92, .14) !important; }
.errtxt { color: #ff9a89 !important; }

.final.warn, .errcard { padding: 12px 16px; border-radius: var(--r-md); }
.final.warn { background: var(--warn-soft); color: var(--warn-deep); }
.errcard { background: var(--err-soft); color: var(--err-deep); }
.final-head { font-weight: 700; margin-bottom: 4px; font-size: 13.5px; }
.small { font-size: 12px; font-weight: 400; }

.thinking-live { background: var(--surface); border: 1px solid color-mix(in srgb, var(--lamp-run) 42%, var(--line)); border-radius: var(--r-md); overflow: hidden; }
.thinking-head { width: 100%; display: flex; align-items: center; gap: 8px; padding: 8px 12px; border: 0; background: transparent; color: var(--fg); font: 13px/20px var(--sans); text-align: left; cursor: pointer; }
.thinking-head:hover { background: var(--hover); }
.thinking-head .dur { margin-left: auto; }
.thinking-tail { padding: 0 12px 9px 38px; font-size: 12px; line-height: 18px; color: var(--muted); display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; word-break: break-word; }
.thinking-full { margin: 0; padding: 10px 12px; border-top: 1px solid var(--line); background: color-mix(in srgb, var(--bg) 45%, var(--surface)); color: var(--fg-2); font: 12px/19px var(--mono); max-height: 280px; overflow: auto; white-space: pre-wrap; word-break: break-word; }

.streaming-wrap { position: relative; }
.stream-caret { display: inline-block; width: 7px; height: 14px; margin-left: 2px; vertical-align: -2px; border-radius: 1px; background: var(--lamp-run); animation: blink 1s steps(2, jump-none) infinite; }

.working { justify-self: start; display: inline-flex; align-items: center; gap: 8px; padding: 5px 12px; border-radius: 999px; background: var(--surface); border: 1px solid var(--line); color: var(--fg-2); font-size: 12.5px; line-height: 18px; }
</style>
