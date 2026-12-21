<script setup lang="ts">
// 用户视角的对话视图：同一份 task_events，按"Agent 说了什么、做了哪些操作、结果如何"重新组织。
// 多轮时详情页按轮切开，每一轮一个 Conversation，用户那句话由详情页画。
// 原始事件（seq / type / payload）在右侧面板的"运行记录"里，给排查问题用。
import { computed, reactive } from 'vue'
import type { TaskEvent } from '../api'
import { t } from '../i18n'
import Markdown from './Markdown.vue'

const props = defineProps<{ events: TaskEvent[]; live: boolean }>()

type Tone = 'muted' | 'ok' | 'warn' | 'err'
interface Step {
  id: string
  label: string
  detail: string
  state: 'running' | 'ok' | 'err'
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
const rel = (p: unknown) => str(p).replace(/^\/workspace\/?/, '') || t('工作区')
const firstLine = (s: string, n = 90) => {
  const l = s.trim().split('\n')[0]
  return l.length > n ? l.slice(0, n) + '…' : l
}

// 工具名 → 中文一句话。认不出的工具照样显示，不会丢
function describe(name: string, args: P): { label: string; detail: string } {
  switch (name) {
    case 'bash': return { label: t('运行命令'), detail: firstLine(str(args.command)) }
    case 'read_file': return { label: t('读取'), detail: rel(args.path) }
    case 'edit_file': return { label: t('修改'), detail: rel(args.path) }
    case 'write_file': return { label: t('写入'), detail: rel(args.path) }
    case 'execute_python': return { label: t('执行 Python'), detail: firstLine(str(args.code)) }
    case 'todo': {
      const items = Array.isArray(args.items) ? (args.items as P[]) : []
      const done = items.filter((i) => ['done', 'completed'].includes(str(i.status))).length
      const cur = items.find((i) => str(i.status) === 'in_progress')
      return { label: t('更新计划'), detail: `${t('{a}/{b} 完成', { a: done, b: items.length })}${cur ? ` · ${t('正在：')}${str(cur.text)}` : ''}` }
    }
    case 'memory_store': return { label: t('记住'), detail: str(args.key) }
    case 'memory_recall': return { label: t('回忆'), detail: str(args.query) }
    case 'memory_update': return { label: t('更新工作记忆'), detail: firstLine(str(args.goal) || str(args.finding)) }
    default: return { label: t('调用 {name}', { name }), detail: '' }
  }
}

const SYSTEM: Record<string, (e: TaskEvent, p: P) => { text: string; tone: Tone } | null> = {
  start: (e) => ({ text: e.attempt > 1 ? t('第 {n} 次执行', { n: e.attempt }) : t('开始执行'), tone: 'muted' }),
  run_started: (_e, p) => ({ text: p.model ? t('使用模型 {m}', { m: str(p.model) }) : t('Agent 启动'), tone: 'muted' }),
  turn_started: () => null, // 详情页按轮切开，用户那句话就是分隔
  test_result: () => null, // 在结果卡片里
  // 一切正常的收尾日志不显示：补丁和测试结果在下面的卡片里，原文在"原始事件"里
  log: (e) => (/^\[artifacts\]|^\[turn\]|^\[venv\]|^\[tests\] exited with code 0$|^\[checkpoint\] 从 attempt/.test(e.message ?? '') ? null : { text: e.message ?? '', tone: 'muted' }),
  usage: () => null, // 在"运行记录"里看
  llm_call: () => null,
  checkpoint: () => null, // 画在航迹上
  resumed: (e) => ({ text: e.message ?? t('从检查点恢复'), tone: 'muted' }),
  lease_expired: () => ({ text: t('执行它的 worker 失联了，任务重新排队，稍后从检查点继续'), tone: 'warn' }),
  dead: (e) => ({ text: e.message ?? t('多次失联，不再重试'), tone: 'err' }),
  done: () => null, // 结果卡片说明了一切
  cancel_requested: () => ({ text: t('收到停止请求，正在停止沙箱…'), tone: 'warn' }),
  cancelled: () => ({ text: t('已停止。已经写好的改动保留，可以接着说'), tone: 'warn' }),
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
      const d = describe(str(p.name), obj(p.args))
      const step: Step = { id: str(p.call_id) || `s${e.seq}`, ...d, state: 'running', args: p.args, result: null }
      byCall.set(step.id, step)
      group.steps.push(step)
      continue
    }
    if (e.type === 'tool_result') {
      const step = byCall.get(str(p.call_id))
      if (step) {
        step.state = p.is_error ? 'err' : 'ok'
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
  const counts = new Map<string, number>()
  for (const s of steps) {
    const k = [t('读取'), t('修改'), t('写入')].includes(s.label) ? `${s.label} ${s.detail}` : s.label
    counts.set(k, (counts.get(k) ?? 0) + 1)
  }
  return [...counts].slice(0, 4).map(([k, n]) => (n > 1 ? `${k} ×${n}` : k)).join(t('、')) + (counts.size > 4 ? ' …' : '')
}
// 航迹上的检查点靠它找到对话里的位置；key 的第一个字符是种类，后面是事件序号
const seqOf = (it: Item) => it.key.slice(1)
const fmtArgs = (a: unknown) => JSON.stringify(a, null, 2)
</script>

<template>
  <div class="conv">
    <template v-for="(it, idx) in items" :key="it.key">
      <div v-if="it.kind === 'system'" :class="['sys', it.tone]" :data-seq="seqOf(it)">{{ it.text }}</div>

      <Markdown v-else-if="it.kind === 'agent'" class="say" :data-seq="seqOf(it)" :text="it.text" />

      <!-- 执行过程：左边一条引导线，不用卡片（DESIGN.md） -->
      <div v-else-if="it.kind === 'tools'" class="tools" :data-seq="seqOf(it)">
        <button class="tools-head" :aria-expanded="expanded(it, idx)" @click="open[it.key] = !expanded(it, idx)">
          <span v-if="it.steps.some((s) => s.state === 'running')" class="lamp run" />
          <span v-else-if="it.steps.some((s) => s.state === 'err')" class="x">✗</span>
          <span v-else class="ok">✓</span>
          <span>{{ it.steps.length > 1 ? t('{n} 个操作', { n: it.steps.length }) : it.steps[0].label }}</span>
          <span class="sum">{{ it.steps.length > 1 ? summary(it.steps) : it.steps[0].detail }}</span>
          <span v-if="it.steps.some((s) => s.state === 'err')" class="fail">{{ t('{n} 个失败', { n: it.steps.filter((s) => s.state === 'err').length }) }}</span>
          <span :class="['chev', { up: expanded(it, idx) }]">⌄</span>
        </button>
        <div v-if="expanded(it, idx)" class="steps">
          <div v-for="s in it.steps" :key="s.id" class="step">
            <button class="step-row" @click="stepOpen[s.id] = !stepOpen[s.id]">
              <span :class="['mark', s.state]">{{ s.state === 'ok' ? '✓' : s.state === 'err' ? '✗' : '' }}</span>
              <span class="label">{{ s.label }}</span>
              <span class="detail mono">{{ s.detail }}</span>
            </button>
            <div v-if="stepOpen[s.id]" class="step-body">
              <pre>{{ fmtArgs(s.args) }}</pre>
              <pre v-if="s.result" :class="{ errtxt: s.state === 'err' }">{{ s.result }}</pre>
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

    <div v-if="live" class="working"><span class="lamp run" />{{ t('Agent 正在工作…') }}</div>
  </div>
</template>

<style scoped>
.conv { display: grid; grid-template-columns: minmax(0, 1fr); gap: 14px; }
.say { font-size: 15px; line-height: 27px; }
.errcard .text { white-space: pre-wrap; word-break: break-word; }

.sys { font-size: 13px; color: var(--muted); }
.sys.ok { color: var(--ok); } .sys.warn { color: var(--warn-deep); } .sys.err { color: var(--err); }

.tools-head { align-self: flex-start; max-width: 100%; display: inline-flex; align-items: center; gap: 8px; min-width: 0; padding: 2px 0; border: 0; background: none; color: var(--fg-2); font: 13px/20px var(--sans); text-align: left; cursor: pointer; }
.tools-head:hover { color: var(--fg); }
.ok { color: var(--lamp-ok); width: 12px; text-align: center; flex: none; }
.x { color: var(--err); width: 12px; text-align: center; flex: none; }
.sum { color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
.fail { color: var(--err); white-space: nowrap; }
.chev { color: var(--muted); line-height: 12px; padding-bottom: 6px; transition: rotate .2s; }
.chev.up { rotate: 180deg; padding: 6px 0 0; }
/* 引导线：每一步挂在线的右边，表示"它为此做了什么" */
.steps { margin: 8px 0 2px 6px; padding: 2px 0 2px 4px; box-shadow: inset 2px 0 0 var(--line-strong); }
.step-row { width: 100%; display: flex; align-items: baseline; gap: 8px; min-width: 0; padding: 4px 4px 4px 12px; border: 0; border-radius: var(--r-sm); background: none; color: var(--fg); font: 13px/20px var(--sans); text-align: left; cursor: pointer; }
.step-row:hover { background: var(--hover); }
.mark { width: 14px; flex: none; text-align: center; color: var(--muted); font-size: 12px; }
.mark.err { color: var(--err); font-weight: 700; }
.mark.running::before { content: ''; display: inline-block; width: 7px; height: 12px; background: var(--lamp-run); animation: blink 1.4s steps(2, jump-none) infinite; }
.label { flex: none; }
.detail { color: var(--muted); font-size: 12.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
.step-body { padding: 4px 4px 8px 34px; display: grid; gap: 6px; }
.step-body pre { padding: 10px 12px; background: var(--log-bg); color: var(--log-fg); border-radius: var(--r-sm); font-size: 12px; line-height: 19px; max-height: 280px; overflow: auto; }
.errtxt { color: #ff9a89 !important; }

.final.warn, .errcard { padding: 12px 16px; border-radius: var(--r-md); }
.final.warn { background: var(--warn-soft); color: var(--warn-deep); }
.errcard { background: var(--err-soft); color: var(--err-deep); }
.final-head { font-weight: 700; margin-bottom: 4px; font-size: 13.5px; }
.small { font-size: 12px; font-weight: 400; }
.working { display: flex; align-items: center; gap: 10px; color: var(--fg-2); font-size: 13px; }
</style>
