<script setup lang="ts">
// 输入框底栏的弹层：点按钮打开，点外面或按 Esc 关上。up = 往上弹（输入框在页面底部时）
import { onUnmounted, ref, watch } from 'vue'

const props = defineProps<{ up?: boolean; width?: number }>()
const open = defineModel<boolean>({ default: false })
const root = ref<HTMLElement | null>(null)

function outside(e: PointerEvent) {
  if (!root.value?.contains(e.target as Node)) open.value = false
}
function esc(e: KeyboardEvent) {
  if (e.key === 'Escape') {
    e.stopPropagation()
    open.value = false
  }
}
watch(open, (o) => {
  if (o) {
    document.addEventListener('pointerdown', outside, true)
    document.addEventListener('keydown', esc, true)
  } else {
    document.removeEventListener('pointerdown', outside, true)
    document.removeEventListener('keydown', esc, true)
  }
})
onUnmounted(() => (open.value = false))
</script>

<template>
  <span ref="root" class="pop-root">
    <slot name="trigger" />
    <div v-if="open" :class="['pop', { up: props.up }]" :style="{ width: `${props.width ?? 380}px` }" role="dialog">
      <slot />
    </div>
  </span>
</template>

<style scoped>
.pop-root { position: relative; display: inline-flex; min-width: 0; }
.pop { position: absolute; left: 0; top: calc(100% + 6px); max-width: calc(100vw - 32px); z-index: 30; padding: 10px; background: var(--surface); border-radius: var(--r-lg); box-shadow: var(--shadow-pop); }
.pop.up { top: auto; bottom: calc(100% + 6px); }
</style>
