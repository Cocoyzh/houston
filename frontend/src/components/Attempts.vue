<script setup lang="ts">
// 执行记录：把同一份 task_events 按 attempt 分组。每次认领 attempt 加一，所以一组就是一次执行。
import { computed } from 'vue'
import type { TaskEvent } from '../api'
import { clock, duration } from '../format'
import { t } from '../i18n'

const props = defineProps<{ events: TaskEvent[] }>()

interface Run {
  attempt: number
  worker: string
  started: string
  ended: string | null
  outcome: string
  tone: 'ok' | 'warn' | 'err' | 'run'
  why: string
  resumed: string
  checkpoints: TaskEvent[]
}

// 一次执行的最后一个事件 → 结局。超时也是 error 事件，具体原因在消息里
const OUTCOME: Record<string, [string, Run['tone']]> = {
  done: ['成功', 'ok'],
  error: ['失败', 'err'],
  cancelled: ['已停止', 'warn'],
  lease_expired: ['worker 失联，重新排队', 'warn'],
  dead: ['worker 失联，不再重试', 'err'],
}

const runs = computed<Run[]>(() => {
  const by = new Map<number, Run>()
  for (const e of props.events) {
    if (e.type === 'start') {
      by.set(e.attempt, {
        attempt: e.attempt, worker: e.message?.match(/worker=(\S+)/)?.[1] ?? '—', started: e.created_at, ended: null,
        outcome: t('执行中'), tone: 'run', why: '', resumed: '', checkpoints: [],
      })
      continue
    }
    const r = by.get(e.attempt)
    if (!r) continue // 还没被认领就取消的任务，没有执行记录
    if (e.type === 'checkpoint') r.checkpoints.push(e)
    else if (e.type === 'resumed') r.resumed = e.message ?? ''
    else if (OUTCOME[e.type]) {
      [r.outcome, r.tone] = OUTCOME[e.type]
      r.outcome = t(r.outcome)
      r.ended = e.created_at
      r.why = e.type === 'done' ? '' : (e.message ?? '')
    }
  }
  return [...by.values()].sort((a, b) => b.attempt - a.attempt)
})
</script>

<template>
  <p v-if="!runs.length" class="empty">{{ t('还没有 worker 执行过这个任务') }}</p>
  <div v-else class="runs">
    <section v-for="r in runs" :key="r.attempt" class="card run">
      <div class="head">
        <b>{{ t('第 {n} 次执行', { n: r.attempt }) }}</b>
        <span :class="['outcome', r.tone]">{{ r.outcome }}</span>
        <span class="spacer" />
        <span class="muted mono">{{ r.worker }}</span>
      </div>
      <div class="meta">
        {{ t('{t} 开始', { t: clock(r.started) }) }}<template v-if="r.ended">{{ t('，{t} 结束，用时 {d}', { t: clock(r.ended), d: duration(r.started, r.ended) }) }}</template>
      </div>
      <p v-if="r.resumed" class="line">{{ r.resumed }}</p>
      <p v-if="r.why" class="line">{{ r.why }}</p>
      <details v-if="r.checkpoints.length">
        <summary>{{ t('{n} 个检查点', { n: r.checkpoints.length }) }}</summary>
        <ol>
          <li v-for="c in r.checkpoints" :key="c.seq"><span class="mono muted">{{ clock(c.created_at) }}</span> {{ c.message }}</li>
        </ol>
      </details>
    </section>
  </div>
</template>

<style scoped>
.runs { display: grid; gap: 12px; }
.run { padding: 12px 14px; background: var(--bg); }
.head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.outcome { font-size: 13px; }
.ok { color: var(--ok); } .warn, .run > .head .run { color: var(--warn-deep); } .err { color: var(--err); }
.meta { font-size: 13px; color: var(--fg-2); margin-top: 4px; }
.line { margin: 8px 0 0; font-size: 13px; white-space: pre-wrap; overflow-wrap: anywhere; }
details { margin-top: 10px; font-size: 13px; }
summary { cursor: pointer; color: var(--fg-2); }
ol { list-style: none; margin: 8px 0 0; padding: 0; display: grid; gap: 4px; }
</style>
