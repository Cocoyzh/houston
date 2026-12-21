<script setup lang="ts">
import { computed } from 'vue'
import Composer from '../components/Composer.vue'
import { statusLabel } from '../format'
import { t } from '../i18n'
import { repoFilter, taskCache } from '../store'

// 最近的几个任务：列表已经加载过，直接从缓存里拿
const recent = computed(() => Array.from(taskCache.values()).filter((x) => !x.archived_at).sort((a, b) => (a.created_at < b.created_at ? 1 : -1)).slice(0, 4))
const LAMP: Record<string, string> = { running: 'run', succeeded: 'ok', failed: 'err', dead: 'err' }
const lamp = (s: string) => LAMP[s] ?? ''
</script>

<template>
  <div class="scroll">
    <div class="new">
      <h1>{{ t('要做什么？') }}</h1>
      <p class="lead">{{ t('选好仓库，写下需求。Houston 在隔离的沙箱里写代码、跑测试；worker 挂了会从检查点接着做，关掉页面也不会停。') }}</p>
      <Composer :repo="repoFilter.startsWith('https://') ? repoFilter : null" />
      <template v-if="recent.length">
        <h2>{{ t('最近的任务') }}</h2>
        <RouterLink v-for="x in recent" :key="x.id" :to="`/tasks/${x.id}`" class="recent">
          <span :class="['lamp', lamp(x.status)]" /><span class="t">{{ x.title }}</span><span class="muted">{{ x.turn > 1 ? t('第 {n} 轮', { n: x.turn }) + ' · ' : '' }}{{ statusLabel(x.status) }}</span>
        </RouterLink>
      </template>
    </div>
  </div>
</template>

<style scoped>
.scroll { height: 100%; overflow-y: auto; }
.new { max-width: 760px; margin: 0 auto; padding: 14vh 32px 64px; }
h1 { font-size: 30px; line-height: 40px; margin-bottom: 8px; }
.lead { color: var(--muted); margin: 0 0 22px; }
h2 { font-size: 12px; line-height: 18px; font-weight: 400; color: var(--muted); margin: 28px 0 6px; }
.recent { display: flex; align-items: center; gap: 12px; padding: 6px 0; font-size: 13.5px; color: var(--fg-2); }
.recent:hover { color: var(--fg); }
.recent .t { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.recent .muted { white-space: nowrap; font-size: 12.5px; }
@media (max-width: 760px) { .new { padding: 12px 16px 28px; } h1 { font-size: 24px; } .lead { display: none; } }
</style>
