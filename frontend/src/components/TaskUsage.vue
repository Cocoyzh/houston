<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { api, type TaskUsageRow } from '../api'
import { errText, num, usd } from '../format'
import { t } from '../i18n'

// refresh 变化时重新加载：任务每报一次用量、以及结束时
const props = defineProps<{ id: string; refresh: unknown }>()
const rows = ref<TaskUsageRow[] | null>(null)
const error = ref('')
async function load() {
  try {
    rows.value = await api.taskUsage(props.id)
    error.value = ''
  } catch (e) {
    error.value = errText(e)
  }
}
onMounted(load)
watch(() => props.refresh, load)

const cost = computed(() => (rows.value ?? []).reduce((a, r) => a + Number(r.cost_usd ?? 0), 0))
const unpriced = computed(() => (rows.value ?? []).some((r) => r.cost_usd === null))
</script>

<template>
  <p v-if="error" class="error">{{ error }}</p>
  <p v-if="rows && !rows.length" class="empty">{{ t('暂无用量记录') }}</p>
  <template v-else-if="rows">
    <div class="table-wrap">
      <table class="table compact">
        <thead>
          <tr><th>{{ t('执行') }}</th><th>{{ t('模型') }}</th><th class="r">{{ t('调用') }}</th><th class="r">{{ t('输入') }}</th><th class="r">{{ t('读缓存') }}</th><th class="r">{{ t('写缓存') }}</th><th class="r">{{ t('输出') }}</th><th class="r">{{ t('成本') }}</th></tr>
        </thead>
        <tbody>
          <tr v-for="r in rows" :key="r.attempt + r.model">
            <td>#{{ r.attempt }}</td>
            <td class="mono">{{ r.model }}</td>
            <td class="r mono">{{ num(r.calls) }}</td>
            <td class="r mono">{{ num(r.input_tokens) }}</td>
            <td class="r mono">{{ num(r.cache_read_tokens) }}</td>
            <td class="r mono">{{ num(r.cache_write_tokens) }}</td>
            <td class="r mono">{{ num(r.output_tokens) }}</td>
            <td class="r mono">{{ r.cost_usd === null ? t('未定价') : usd(Number(r.cost_usd)) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <p class="muted small">{{ t('估算成本合计 {c}', { c: usd(cost) }) }}<template v-if="unpriced">{{ t('，不含未定价模型') }}</template></p>
  </template>
</template>

<style scoped>
.compact th, .compact td { padding: 6px 8px; font-size: 12px; }
.compact .mono { font-size: 12px; }
.small { font-size: 12px; margin: 8px 0 0; }
.empty { padding: 12px 0; font-size: 13px; }
</style>
