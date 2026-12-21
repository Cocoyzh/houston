<script setup lang="ts">
// 控制台状态灯。灯只是辅助，旁边必须有文字说明状态（iconOnly 时文字给读屏软件）
import { computed } from 'vue'
import { statusLabel } from '../format'

const props = defineProps<{ status: string; cancelling?: boolean; iconOnly?: boolean }>()
const label = computed(() => (props.cancelling ? '正在取消' : statusLabel(props.status)))
</script>

<template>
  <span :class="['status', status]" :title="iconOnly ? label : undefined"><i /><span :class="{ sr: iconOnly }">{{ label }}</span></span>
</template>

<style scoped>
.status { display: inline-flex; align-items: center; gap: 8px; white-space: nowrap; }
i { width: 7px; height: 14px; flex: none; background: var(--muted); }
.running i { background: var(--lamp-run); animation: lamp 1.6s steps(2, jump-none) infinite; }
.succeeded i { background: var(--lamp-ok); }
.failed i, .dead i { background: var(--lamp-err); }
.pending i { background: none; box-shadow: inset 0 0 0 2px var(--muted); }
@keyframes lamp { to { opacity: .35; } }
</style>
