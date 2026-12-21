<script setup lang="ts">
import { t } from '../i18n'
import { computed, onMounted, ref, watch } from 'vue'
import Icon from '../components/Icon.vue'
import { api, type UsageReport } from '../api'
import { errText, num, usd } from '../format'

const RANGES = [7, 30, 90]
const days = ref(30)
const report = ref<UsageReport | null>(null)
const error = ref('')
const tz = Intl.DateTimeFormat().resolvedOptions().timeZone

async function load() {
  const want = days.value
  try {
    const r = await api.dailyUsage(want, tz)
    if (want !== days.value) return // 切换得快时，丢掉先发后到的旧结果
    report.value = r
    error.value = ''
  } catch (e) {
    if (want === days.value) error.value = errText(e)
  }
}
onMounted(load)
watch(days, load)

// 最近的日子在最上面
const rows = computed(() => [...(report.value?.items ?? [])].reverse())
const total = computed(() =>
  rows.value.reduce(
    (a, r) => ({
      calls: a.calls + r.calls,
      input: a.input + r.input_tokens + r.cache_read_tokens + r.cache_write_tokens,
      output: a.output + r.output_tokens,
      cost: a.cost + Number(r.cost_usd),
      unpriced: a.unpriced + r.unpriced_calls,
    }),
    { calls: 0, input: 0, output: 0, cost: 0, unpriced: 0 },
  ),
)
</script>

<template>
  <div class="page">
    <header class="page-head">
      <RouterLink to="/" class="btn mobile-back"><Icon name="back" />{{ t('任务') }}</RouterLink>
      <h1>{{ t('用量') }}</h1>
      <span class="spacer" />
      <div class="seg" role="group" :aria-label="t('时间范围')">
        <button v-for="d in RANGES" :key="d" :class="{ on: days === d }" :aria-pressed="days === d" @click="days = d">{{ t('近 {d} 天', { d }) }}</button>
      </div>
    </header>
        <p v-if="error" class="error">{{ error }}</p>

        <template v-if="report">
          <section class="card stats">
            <div><div class="k">{{ t('估算成本') }}</div><div class="n">{{ usd(total.cost) }}</div></div>
            <div><div class="k">{{ t('LLM 调用') }}</div><div class="n">{{ num(total.calls) }}</div></div>
            <div><div class="k">{{ t('输入 token') }}</div><div class="n">{{ num(total.input) }}</div></div>
            <div><div class="k">{{ t('输出 token') }}</div><div class="n">{{ num(total.output) }}</div></div>
          </section>
          <p v-if="total.unpriced" class="notice">{{ t('有 {n} 次调用的模型没有配置单价，没有算进成本，实际花费会更高。', { n: num(total.unpriced) }) }}</p>

          <p v-if="!rows.length" class="card empty">{{ t('这段时间没有 LLM 用量。演示 Agent 不调用 LLM，不会产生用量。') }}</p>
          <div v-else class="card table-wrap">
            <table class="table">
              <thead>
                <tr><th>{{ t('日期') }}</th><th>{{ t('模型') }}</th><th class="r">{{ t('调用') }}</th><th class="r">{{ t('输入') }}</th><th class="r">{{ t('读缓存') }}</th><th class="r">{{ t('写缓存') }}</th><th class="r">{{ t('输出') }}</th><th class="r">{{ t('成本') }}</th></tr>
              </thead>
              <tbody>
                <tr v-for="r in rows" :key="r.day + r.model">
                  <td class="mono">{{ r.day }}</td>
                  <td class="mono">{{ r.model }}</td>
                  <td class="r mono">{{ num(r.calls) }}</td>
                  <td class="r mono">{{ num(r.input_tokens) }}</td>
                  <td class="r mono">{{ num(r.cache_read_tokens) }}</td>
                  <td class="r mono">{{ num(r.cache_write_tokens) }}</td>
                  <td class="r mono">{{ num(r.output_tokens) }}</td>
                  <td class="r mono">{{ r.unpriced_calls === r.calls ? t('未定价') : usd(Number(r.cost_usd)) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="muted foot">{{ t('按 {tz} 的日期统计', { tz: report.tz }) }}</p>
        </template>
  </div>
</template>

<style scoped>
.stats { display: grid; grid-template-columns: repeat(4, 1fr); margin-bottom: 16px; }
.stats > div { padding: 16px;  }
.stats > div:last-child { border-right: 0; }
.k { font-size: 12px; color: var(--muted); margin-bottom: 4px; }
.n { font-size: 24px; line-height: 32px; font-weight: 700;  }
.foot { font-size: 12px; }
@media (max-width: 640px) {
  .stats { grid-template-columns: 1fr 1fr; }
  .stats > div:nth-child(2) { border-right: 0; }
  .stats > div:nth-child(-n + 2) { border-bottom: 1px solid var(--line); }
}
</style>
