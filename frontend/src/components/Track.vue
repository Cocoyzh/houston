<script setup lang="ts">
// 航迹：一条时间轴，从提交画到结束。实心 = Agent 在工作，斜纹 = worker 失联、没有进展，细线 = 排队。
// 刻度是检查点，点一下跳到对话里对应的位置。
// 多轮（P0.5）：两轮之间的空闲（上一轮结束到下一轮开始，可能隔了几小时）压成一小段虚线，
// 否则第一轮会被挤成一条缝。竖线是每一轮的起点，上面标"第 n 轮"
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import type { TaskEvent } from '../api'
import { duration } from '../format'
import { t } from '../i18n'

const props = defineProps<{ events: TaskEvent[]; from: string; to: string | null; now: number }>()
const emit = defineEmits<{ jump: [seq: number]; jumpTurn: [turn: number] }>()

const trackEl = ref<HTMLElement | null>(null)
const trackWidth = ref(600)
const liveNow = ref(Date.now())
let ro: ResizeObserver | null = null
let ticker: number | undefined

function stopTicker() {
  if (ticker !== undefined) {
    clearInterval(ticker)
    ticker = undefined
  }
}
function startTicker() {
  stopTicker()
  if (props.to !== null) return
  liveNow.value = Date.now()
  // 运行中 100ms 更新一次配合短线性过渡，消除原先 1s 跳变导致的卡顿感
  ticker = window.setInterval(() => {
    if (!document.hidden) liveNow.value = Date.now()
  }, 100)
}
function onVisibility() {
  if (!document.hidden && props.to === null) liveNow.value = Date.now()
}

watch(() => props.to, (v) => {
  if (v === null) startTicker()
  else stopTicker()
}, { immediate: true })

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibility)
  if (!trackEl.value || typeof ResizeObserver === 'undefined') return
  trackWidth.value = trackEl.value.clientWidth || 600
  ro = new ResizeObserver((entries) => {
    const w = entries[0]?.contentRect.width
    if (w) trackWidth.value = w
  })
  ro.observe(trackEl.value)
})
onUnmounted(() => {
  stopTicker()
  document.removeEventListener('visibilitychange', onVisibility)
  ro?.disconnect()
})

const ms = (s: string) => new Date(s).getTime()
const iso = (n: number) => new Date(n).toISOString()
const ENDS: Record<string, string> = { done: 'ok', error: 'err', cancelled: 'off', lease_expired: 'lost', dead: 'lost' }
const IDLE_SHARE = 0.08 // 每段空闲压成工作时长的 8%

const view = computed(() => {
  const t0 = ms(props.from)
  let maxEventTm = t0
  for (const e of props.events) {
    const tm = ms(e.created_at)
    if (tm > maxEventTm) maxEventTm = tm
  }
  const clockNow = props.to ? ms(props.to) : Math.max(props.now, liveNow.value)
  const end = Math.max(clockNow, maxEventTm, t0 + 1000)

  // 先找出空闲段：turn_started 之前最后一个事件 → turn_started
  const idles: [number, number][] = []
  let prev = t0
  for (const e of props.events) {
    const tm = ms(e.created_at)
    if (e.type === 'turn_started' && tm > prev) idles.push([prev, tm])
    prev = tm
  }
  const idleTotal = idles.reduce((s, [a, b]) => s + (b - a), 0)
  const w = Math.max((end - t0 - idleTotal) * IDLE_SHARE, 1)
  // 真实时间 → 压缩后的时间：落在空闲段里的部分按比例缩到 w
  const v = (tm: number) => {
    let x = tm - t0
    for (const [a, b] of idles) {
      const over = Math.min(Math.max(tm - a, 0), b - a)
      x += (over / (b - a)) * w - over
    }
    return x
  }
  const total = v(end)
  const x = (tm: number) => Math.min(100, Math.max(0, (v(tm) / total) * 100))

  const bars: { key: string; tone: string; a: number; b: number; title: string }[] = []
  const marks: { seq: number; x: number; title: string }[] = []
  const turns: { n: number; x: number; title: string }[] = [{ n: 1, x: 0, title: t('第 {n} 轮', { n: 1 }) }]
  let start: TaskEvent | null = null
  let last = t0 // 这次执行最后一次有动静的时间
  let gap: number | null = null

  const bar = (key: string, tone: string, a: number, b: number, title: string) => bars.push({ key, tone, a: x(a), b: x(b), title })
  for (const [a, b] of idles) bar(`i${a}`, 'idle', a, b, t('空闲 {d}（压缩显示）', { d: duration(iso(a), iso(b)) }))
  for (const e of props.events) {
    const tm = ms(e.created_at)
    if (e.type === 'turn_started') {
      const n = Number((e.payload as { turn?: number } | null)?.turn) || turns.length + 1
      const idle = idles[turns.length - 1]
      const suffix = idle ? t('（{d} 后）', { d: duration(iso(idle[0]), iso(idle[1])) }) : ''
      turns.push({ n, x: x(tm), title: `${t('第 {n} 轮', { n })}${suffix}` })
    } else if (e.type === 'start') {
      if (gap !== null) bar(`g${e.seq}`, 'lost', gap, tm, t('worker 失联，{d} 后由另一个 worker 接手', { d: duration(iso(gap), e.created_at) }))
      gap = null
      start = e
    } else if (start && ENDS[e.type]) {
      const lost = ENDS[e.type] === 'lost'
      bar(`r${start.seq}`, lost ? 'run' : ENDS[e.type], ms(start.created_at), lost ? last : tm, t('第 {n} 次执行', { n: start.attempt }))
      if (lost) gap = last
      start = null
    } else if (e.type === 'checkpoint') marks.push({ seq: e.seq, x: x(tm), title: e.message ?? t('检查点') })
    last = tm
  }
  if (start) bar(`r${start.seq}`, 'run live', ms(start.created_at), end, t('第 {n} 次执行', { n: start.attempt }))
  if (gap !== null) bar('gap', 'lost', gap, end, t('worker 失联，等待接手'))
  return { bars, marks, turns, idles }
})

// 按实际宽度动态抽稀轮次标签，避免多轮时重叠成一团；完整信息留在 hover title 里
const visibleLabels = computed(() => {
  const turns = view.value.turns
  if (turns.length <= 1) return []
  const width = Math.max(trackWidth.value, 120)
  const compact = width / turns.length < 64
  const minGap = compact ? 34 : 56
  const out: { n: number; x: number; text: string; title: string; alignEnd: boolean }[] = []
  const lastPx = (turns[turns.length - 1].x / 100) * width
  let prevPx = -Infinity
  for (let i = 0; i < turns.length; i++) {
    const tn = turns[i]
    const px = (tn.x / 100) * width
    const isLast = i === turns.length - 1
    if (i > 0 && !isLast) {
      if (px - prevPx < minGap) continue
      if (lastPx - px < minGap) continue
    }
    if (isLast && px - prevPx < minGap && out.length > 0) {
      // 尽量保留最后一轮，如果空间实在不够且上一项不是第 1 轮就替换掉上一项
      if (out.length > 1) out.pop()
      else continue
    }
    const text = compact ? `#${tn.n}` : t('第 {n} 轮', { n: tn.n })
    out.push({ n: tn.n, x: tn.x, text, title: tn.title, alignEnd: px + minGap > width })
    prevPx = px
  }
  return out
})

const summary = computed(() => `${t('航迹')}：${view.value.bars.map((b) => b.title).join(', ') || t('排队中')}, ${t('{n} 个检查点', { n: view.value.marks.length })}`)
</script>

<template>
  <div class="wrap">
    <div v-if="visibleLabels.length" class="labels">
      <button v-for="lb in visibleLabels" :key="lb.n" type="button" :style="{ left: `${lb.x}%` }" :class="{ last: lb.alignEnd }" :title="lb.title" @click="emit('jumpTurn', lb.n)">{{ lb.text }}</button>
    </div>
    <div ref="trackEl" class="track" role="group" :aria-label="summary">
      <span v-for="b in view.bars" :key="b.key" :class="['bar', b.tone]" :style="{ left: `${b.a}%`, width: `${b.b - b.a}%` }" :title="b.title" />
      <button v-for="tn in view.turns.slice(1)" :key="tn.n" type="button" tabindex="-1" class="sep" :style="{ left: `${tn.x}%` }" :title="tn.title" :aria-label="tn.title" @click="emit('jumpTurn', tn.n)" />
      <button v-for="m in view.marks" :key="m.seq" type="button" tabindex="-1" class="mark" :style="{ left: `${m.x}%` }" :title="m.title" :aria-label="m.title" @click="emit('jump', m.seq)" />
    </div>
  </div>
</template>

<style scoped>
.wrap { min-width: 0; }
.labels { position: relative; height: 18px; margin-bottom: 2px; font-size: 11.5px; line-height: 18px; color: var(--muted); overflow: hidden; }
.labels button { position: absolute; top: 0; padding: 0; border: 0; background: none; color: inherit; font: inherit; white-space: nowrap; cursor: pointer; }
.labels button:hover { color: var(--fg); }
.labels button.last { transform: translateX(-100%); }
.track { position: relative; height: 18px; }
.bar.idle { top: 8px; height: 2px; border-radius: 0; background: repeating-linear-gradient(90deg, var(--muted) 0 3px, transparent 3px 7px); }
.sep { position: absolute; top: -2px; width: 10px; height: 22px; margin-left: -5px; padding: 0; border: 0; background: none; cursor: pointer; transition: left .14s linear; }
.sep::after { content: ''; position: absolute; left: 4px; top: 0; width: 2px; height: 22px; background: var(--fg); }
.sep:hover::after { left: 3px; width: 4px; }
.track::before { content: ''; position: absolute; inset: 8px 0; border-radius: 2px; background: var(--line-strong); }
.bar { position: absolute; top: 3px; height: 12px; min-width: 3px; border-radius: 2px; background: var(--fg-2); transition: left .14s linear, width .14s linear; }
.bar.live { background: var(--lamp-run); overflow: hidden; }
.bar.live::after { content: ''; position: absolute; inset: 0; width: 45%; background: linear-gradient(90deg, transparent, rgba(255, 255, 255, .36), transparent); transform: translateX(-120%); will-change: transform; animation: track-sheen 1.8s cubic-bezier(.4, 0, .2, 1) infinite; }
@keyframes track-sheen { 0% { transform: translateX(-120%); } 100% { transform: translateX(320%); } }
.bar.ok { background: var(--lamp-ok); } .bar.err { background: var(--lamp-err); } .bar.off { background: var(--muted); }
.bar.lost { background: repeating-linear-gradient(115deg, var(--lamp-run) 0 2px, var(--bg) 2px 7px); }
.mark { position: absolute; top: 0; width: 12px; height: 18px; margin-left: -6px; padding: 0; border: 0; background: none; cursor: pointer; transition: left .14s linear; }
.mark::after { content: ''; position: absolute; left: 5px; top: 0; width: 2px; height: 18px; background: var(--fg); box-shadow: 0 0 0 1px var(--bg); }
.mark:hover::after { left: 4px; width: 4px; }
</style>
