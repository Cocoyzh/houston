<script setup lang="ts">
// 测试结果：优先用后端的结构化结果（test_result.json，P0.5），结论只看退出码；
// 更早的任务没有它，退回去从测试输出里认（parse.ts）
import { computed } from 'vue'
import type { TestResult } from '../api'
import { t } from '../i18n'
import { summarizeTests } from '../parse'

const props = defineProps<{ result: TestResult | null; output?: string | null }>()

const s = computed<{ tone: 'ok' | 'err' | 'unk'; label: string; title: string }>(() => {
  const r = props.result
  if (!r) {
    const old = summarizeTests(props.output ?? '')
    return { tone: old.ok === true ? 'ok' : old.ok === false ? 'err' : 'unk', label: old.label, title: '' }
  }
  const c = r.counts
  const bad = c ? (c.failed ?? 0) + (c.errors ?? 0) : 0
  const ratio = c && (c.passed !== undefined || bad) ? ` ${c.passed ?? 0}/${(c.passed ?? 0) + bad}` : ''
  const title = `${r.command} · ${t('退出码')} ${r.exit_code ?? '—'} · ${r.duration_s}s`
  switch (r.outcome) {
    case 'passed': return { tone: 'ok', label: t('测试{r} 通过', { r: ratio }), title }
    case 'failed': return { tone: 'err', label: t('测试{r} 未通过', { r: ratio }), title }
    case 'timeout': return { tone: 'err', label: t('测试超时'), title }
    default: return { tone: 'unk', label: t('测试没跑成（退出码 {c}）', { c: r.exit_code ?? '—' }), title }
  }
})
</script>

<template>
  <span class="tb" :title="s.title"><span :class="['lamp', s.tone]" />{{ s.label }}</span>
</template>

<style scoped>
.tb { display: inline-flex; align-items: center; gap: 6px; color: var(--fg); white-space: nowrap; }
.lamp.unk { background: var(--lamp-run); }
</style>
