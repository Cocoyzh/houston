<script setup lang="ts">
// 航迹：一条时间轴，从提交画到结束。实心 = Agent 在工作，斜纹 = worker 失联、没有进展，细线 = 排队。
// 刻度是检查点，点一下跳到对话里对应的位置。
// 多轮（P0.5）：两轮之间的空闲（上一轮结束到下一轮开始，可能隔了几小时）压成一小段虚线，
// 否则第一轮会被挤成一条缝。竖线是每一轮的起点，上面标"第 n 轮"
import { computed } from 'vue'
import type { TaskEvent } from '../api'
import { duration } from '../format'
import { t } from '../i18n'

const props = defineProps<{ events: TaskEvent[]; from: string; to: string | null; now: number }>()
const emit = defineEmits<{ jump: [seq: number] }>()

const ms = (s: string) => new Date(s).getTime()
const iso = (n: number) => new Date(n).toISOString()
const ENDS: Record<string, string> = { done: 'ok', error: 'err', cancelled: 'off', lease_expired: 'lost', dead: 'lost' }
const IDLE_SHARE = 0.08 // 每段空闲压成工作时长的 8%

const view = computed(() => {
  const t0 = ms(props.from)
  const end = Math.max(props.to ? ms(props.to) : props.now, t0 + 1000)

  // 先找出空闲段：turn_started 之前最后一个事件 → turn_started
  const idles: [number, number][] = []
  let prev = t0
  for (const e of props.events) {
    const t = ms(e.created_at)
    if (e.type === 'turn_started' && t > prev) idles.push([prev, t])
    prev = t
  }
  const idleTotal = idles.reduce((s, [a, b]) => s + (b - a), 0)
  const w = Math.max((end - t0 - idleTotal) * IDLE_SHARE, 1)
  // 真实时间 → 压缩后的时间：落在空闲段里的部分按比例缩到 w
  const v = (t: number) => {
    let x = t - t0
    for (const [a, b] of idles) {
      const over = Math.min(Math.max(t - a, 0), b - a)
      x += (over / (b - a)) * w - over
    }
    return x
  }
  const total = v(end)
  const x = (t: number) => Math.min(100, Math.max(0, (v(t) / total) * 100))

  const bars: { key: string; tone: string; a: number; b: number; title: string }[] = []
  const marks: { seq: number; x: number; title: string }[] = []
  const turns: { n: number; x: number; title: string }[] = [{ n: 1, x: 0, title: '' }]
  let start: TaskEvent | null = null
  let last = t0 // 这次执行最后一次有动静的时间
  let gap: number | null = null

  const bar = (key: string, tone: string, a: number, b: number, title: string) => bars.push({ key, tone, a: x(a), b: x(b), title })
  for (const [a, b] of idles) bar(`i${a}`, 'idle', a, b, t('空闲 {d}（压缩显示）', { d: duration(iso(a), iso(b)) }))
  for (const e of props.events) {
    const tm = ms(e.created_at)
    if (e.type === 'turn_started') {
      const n = Number((e.payload as { turn?: number } | null)?.turn) || turns.length + 1
      turns.push({ n, x: x(tm), title: t('第 {n} 轮开始', { n }) })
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
const summary = computed(() => `${t('航迹')}：${view.value.bars.map((b) => b.title).join(', ') || t('排队中')}, ${t('{n} 个检查点', { n: view.value.marks.length })}`)
</script>

<template>
  <div class="wrap">
    <div v-if="view.turns.length > 1" class="labels" aria-hidden="true">
      <span v-for="(tn, i) in view.turns" :key="tn.n" :style="{ left: `${tn.x}%` }" :class="{ last: i === view.turns.length - 1 && tn.x > 70 }">{{ t('第 {n} 轮', { n: tn.n }) }}<template v-if="i > 0 && view.idles[i - 1]">{{ t('（{d} 后）', { d: duration(iso(view.idles[i - 1][0]), iso(view.idles[i - 1][1])) }) }}</template></span>
    </div>
    <div class="track" role="group" :aria-label="summary">
      <span v-for="b in view.bars" :key="b.key" :class="['bar', b.tone]" :style="{ left: `${b.a}%`, width: `${b.b - b.a}%` }" :title="b.title" />
      <span v-for="tn in view.turns.slice(1)" :key="tn.n" class="sep" :style="{ left: `${tn.x}%` }" :title="tn.title" />
      <button v-for="m in view.marks" :key="m.seq" tabindex="-1" class="mark" :style="{ left: `${m.x}%` }" :title="m.title" :aria-label="m.title" @click="emit('jump', m.seq)" />
    </div>
  </div>
</template>

<style scoped>
.labels { position: relative; height: 16px; margin-bottom: 2px; font-size: 11.5px; line-height: 16px; color: var(--muted); }
.labels span { position: absolute; top: 0; white-space: nowrap; }
.labels span.last { transform: translateX(-100%); }
.track { position: relative; height: 18px; }
.bar.idle { top: 8px; height: 2px; background: repeating-linear-gradient(90deg, var(--muted) 0 3px, transparent 3px 7px); }
.sep { position: absolute; top: -2px; width: 2px; height: 22px; margin-left: -1px; background: var(--fg); }
.track::before { content: ''; position: absolute; inset: 8px 0; background: var(--line-strong); }
.bar { position: absolute; top: 3px; height: 12px; min-width: 3px; background: var(--fg-2); }
.bar.live { background: var(--lamp-run); }
.bar.live, .mark { transition: left 1s linear, width 1s linear; }
.bar.ok { background: var(--lamp-ok); } .bar.err { background: var(--lamp-err); } .bar.off { background: var(--muted); }
.bar.lost { background: repeating-linear-gradient(115deg, var(--lamp-run) 0 2px, var(--bg) 2px 7px); }
.mark { position: absolute; top: 0; width: 12px; height: 18px; margin-left: -6px; padding: 0; border: 0; background: none; cursor: pointer; }
.mark::after { content: ''; position: absolute; left: 5px; top: 0; width: 2px; height: 18px; background: var(--fg); box-shadow: 0 0 0 1px var(--bg); }
.mark:hover::after { left: 4px; width: 4px; }
</style>
