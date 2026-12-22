<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from './api'
import Dialog from './components/Dialog.vue'
import Icon from './components/Icon.vue'
import TaskRail from './components/TaskRail.vue'
import { t } from './i18n'
import { prefs } from './prefs'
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

// ⌘B / Ctrl+B 收起或展开左侧栏；C 新建任务。正在输入或有弹窗时不拦截
async function onKey(e: KeyboardEvent) {
  if (!inside.value || e.isComposing) return
  if ((e.target as HTMLElement).closest('input, textarea, select, dialog')) return
  if ((e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === 'b') {
    e.preventDefault()
    prefs.sideCollapsed = !prefs.sideCollapsed
    return
  }
  if (e.metaKey || e.ctrlKey || e.altKey || e.key !== 'c') return
  e.preventDefault()
  await router.push('/')
  await nextTick()
  focusComposer.value++
}
onMounted(() => window.addEventListener('keydown', onKey))
onUnmounted(() => {
  window.removeEventListener('keydown', onKey)
  stopResize()
})

// 左侧栏拖拽调宽（180–560px），双击恢复默认
const resizing = ref(false)
let startX = 0
let startW = 264
function onResizeMove(e: PointerEvent) {
  const max = Math.min(560, Math.max(240, window.innerWidth - 360))
  prefs.sideWidth = Math.min(max, Math.max(180, Math.round(startW + (e.clientX - startX))))
}
function stopResize() {
  if (!resizing.value) return
  resizing.value = false
  document.body.style.userSelect = ''
  document.body.style.cursor = ''
  window.removeEventListener('pointermove', onResizeMove)
  window.removeEventListener('pointerup', stopResize)
  window.removeEventListener('pointercancel', stopResize)
}
function startResize(e: PointerEvent) {
  if (e.button !== 0) return
  e.preventDefault()
  try { (e.currentTarget as HTMLElement | null)?.setPointerCapture(e.pointerId) } catch { /* ignore */ }
  resizing.value = true
  startX = e.clientX
  startW = prefs.sideWidth
  document.body.style.userSelect = 'none'
  document.body.style.cursor = 'col-resize'
  window.addEventListener('pointermove', onResizeMove)
  window.addEventListener('pointerup', stopResize)
  window.addEventListener('pointercancel', stopResize)
}
</script>

<template>
  <div v-if="inside" :class="['shell', { home: route.path === '/', collapsed: prefs.sideCollapsed, resizing }]" :style="{ '--side-w': `${prefs.sideWidth}px` }">
    <aside class="side" :aria-hidden="prefs.sideCollapsed || undefined">
      <div class="side-clip">
        <div class="side-inner">
          <TaskRail />
        </div>
      </div>
      <div :class="['resizer', { active: resizing }]" role="separator" aria-orientation="vertical" @pointerdown="startResize" @dragstart.prevent @dblclick="prefs.sideWidth = 264" />
    </aside>
    <main>
      <button
        v-if="prefs.sideCollapsed"
        type="button"
        class="expand-side"
        :title="t('展开侧栏（⌘B）')"
        :aria-label="t('展开侧栏')"
        @click="prefs.sideCollapsed = false"
      >
        <Icon name="sidebar" />
      </button>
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
.shell { display: grid; grid-template-columns: var(--side-w, 264px) minmax(0, 1fr); height: 100dvh; --side-gap: 0px; transition: grid-template-columns .22s cubic-bezier(.22, 1, .36, 1); }
.shell.resizing { transition: none; }
.shell.collapsed { grid-template-columns: 0px minmax(0, 1fr); --side-gap: 36px; }
main { position: relative; min-width: 0; min-height: 0; overflow: hidden; background: var(--bg); }
.side { position: relative; min-width: 0; min-height: 0; background: var(--side); }
.side-clip { width: 100%; height: 100%; overflow: hidden; }
.side-inner { width: var(--side-w, 264px); height: 100%; }
.shell.collapsed .resizer { display: none; }
.expand-side { position: absolute; top: 13px; left: 14px; z-index: 15; width: 32px; height: 32px; padding: 0; border: 0; border-radius: var(--r-sm); background: var(--surface-2); color: var(--fg-2); display: grid; place-items: center; cursor: pointer; transition: background .12s, color .12s; }
.expand-side:hover { background: var(--line-strong); color: var(--fg); }
.resizer { position: absolute; top: 0; right: -6px; bottom: 0; width: 12px; cursor: col-resize; z-index: 25; touch-action: none; }
.resizer::before { content: ''; position: absolute; top: 50%; left: 5px; width: 2px; height: 28px; translate: 0 -50%; border-radius: 2px; background: var(--line-strong); opacity: .55; transition: opacity .12s, background .12s, width .12s; }
.resizer::after { content: ''; position: absolute; top: 0; bottom: 0; left: 5px; width: 2px; background: transparent; transition: background .12s; }
.resizer:hover::after, .resizer.active::after { background: var(--fg-2); width: 3px; left: 4.5px; }
.resizer:hover::before, .resizer.active::before { opacity: 0; }

/* 手机：首页是输入框加列表，其余页面只显示内容 */
@media (max-width: 760px) {
  .resizer, .expand-side { display: none; }
  .shell { display: block; height: auto; min-height: 100dvh; --side-gap: 0px !important; transition: none; }
  .side-inner { width: auto; }
  .shell:not(.home) .side { display: none; }
  .shell:not(.home) main { height: 100dvh; }
  .home { display: flex !important; flex-direction: column; }
  .home main { order: 0; overflow: visible; }
  .home .side { order: 1; }
}
</style>
