<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from './api'
import Dialog from './components/Dialog.vue'
import TaskRail from './components/TaskRail.vue'
import { focusComposer, loadRepos, toasts, user } from './store'

const route = useRoute()
const router = useRouter()
const inside = computed(() => route.matched.length > 0 && route.path !== '/login')

// 进入应用时问一次"我是谁"；没登录的话 401 会跳到登录页
watch(inside, async (yes) => {
  if (!yes) return
  user.value = await api.me().catch(() => null)
  if (user.value) loadRepos()
}, { immediate: true })

// C 新建任务。正在输入、带修饰键、或有弹窗时不拦截
async function onKey(e: KeyboardEvent) {
  if (!inside.value || e.metaKey || e.ctrlKey || e.altKey || e.isComposing || e.key !== 'c') return
  if ((e.target as HTMLElement).closest('input, textarea, select, dialog')) return
  e.preventDefault()
  await router.push('/')
  await nextTick()
  focusComposer.value++
}
onMounted(() => window.addEventListener('keydown', onKey))
onUnmounted(() => window.removeEventListener('keydown', onKey))
</script>

<template>
  <div v-if="inside" :class="['shell', { home: route.path === '/' }]">
    <aside class="side"><TaskRail /></aside>
    <main>
      <!-- key：从一个任务跳到另一个任务时重建组件，旧的 EventSource 随 onUnmounted 关闭 -->
      <RouterView :key="route.path.startsWith('/settings') ? '/settings' : route.path" />
    </main>
  </div>
  <RouterView v-else />

  <Dialog />
  <div class="toasts" role="status" aria-live="polite">
    <TransitionGroup name="toast">
      <div v-for="t in toasts" :key="t.id" :class="['toast', { bad: t.bad }]">{{ t.text }}</div>
    </TransitionGroup>
  </div>
</template>

<style src="./style.css"></style>
<style scoped>
.shell { display: grid; grid-template-columns: 264px minmax(0, 1fr); height: 100dvh; }
main { min-width: 0; min-height: 0; overflow: hidden; background: var(--bg); }
.side { min-height: 0; background: var(--side); }

/* 手机：首页是输入框加列表，其余页面只显示内容 */
@media (max-width: 760px) {
  .shell { display: block; height: auto; min-height: 100dvh; }
  .shell:not(.home) .side { display: none; }
  .shell:not(.home) main { height: 100dvh; }
  .home { display: flex !important; flex-direction: column; }
  .home main { order: 0; overflow: visible; }
  .home .side { order: 1; }
}
</style>
