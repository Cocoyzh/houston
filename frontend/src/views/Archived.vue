<script setup lang="ts">
// 已归档的任务（P0.5）：默认列表里不显示。只读，不能再继续对话；取消归档后可以
import { onMounted, ref } from 'vue'
import { api, type Task } from '../api'
import { ago, errText, repoName, statusLabel } from '../format'
import { t } from '../i18n'
import { railRefresh, taskCache, toast } from '../store'

const tasks = ref<Task[] | null>(null)
const next = ref<string | null>(null)
const error = ref('')
async function load(more = false) {
  try {
    const page = await api.listTasks({ archived: true, before: more ? next.value : null })
    page.items.forEach((x) => taskCache.set(x.id, x))
    tasks.value = more ? [...(tasks.value ?? []), ...page.items] : page.items
    next.value = page.next_cursor
  } catch (e) {
    error.value = errText(e)
  }
}
onMounted(() => load())

async function restore(x: Task) {
  try {
    await api.unarchiveTask(x.id)
    tasks.value = tasks.value!.filter((y) => y.id !== x.id)
    railRefresh.value++
    toast(t('已取消归档'))
  } catch (e) {
    toast(errText(e), true)
  }
}
</script>

<template>
  <div class="page scroll">
    <header class="page-head"><h1>{{ t('已归档') }}</h1></header>
    <p class="intro">{{ t('归档的任务只读，不能再继续对话，工作区会被回收；改动、日志和产物都还在。') }}</p>
    <p v-if="error" class="error">{{ error }}</p>
    <p v-if="tasks && !tasks.length" class="empty">{{ t('没有归档的任务') }}</p>
    <div v-else-if="tasks" class="list">
      <div v-for="x in tasks" :key="x.id" class="row">
        <RouterLink :to="`/tasks/${x.id}`" class="t">{{ x.title }}</RouterLink>
        <span class="muted">{{ statusLabel(x.status) }}</span>
        <span v-if="x.repo_url" class="muted">{{ repoName(x.repo_url) }}</span>
        <span class="muted">{{ ago(x.archived_at!) }}</span>
        <button class="btn small" @click="restore(x)">{{ t('取消归档') }}</button>
      </div>
      <button v-if="next" class="btn small more" @click="load(true)">{{ t('加载更早的任务') }}</button>
    </div>
  </div>
</template>

<style scoped>
.scroll { height: 100%; overflow-y: auto; max-width: 860px; }
.intro { color: var(--fg-2); margin: 0 0 16px; }
.list { background: var(--surface); border-radius: var(--r-lg); }
.row { display: grid; grid-template-columns: minmax(0, 1fr) auto auto auto auto; gap: 14px; align-items: center; padding: 10px 16px; font-size: 13px; }
.row + .row { border-top: 1px solid var(--line); }
.t { color: var(--fg); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.more { margin: 10px 16px 14px; }
</style>
