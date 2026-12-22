<script setup lang="ts">
// 16px 线性图标。只放用到的，不引入图标库
const PATHS = {
  plus: 'M8 3v10M3 8h10',
  tasks: 'M6 4h7M6 8h7M6 12h7M3 4h.01M3 8h.01M3 12h.01',
  chart: 'M3 13V8M8 13V3M13 13V6',
  key: 'M9.5 6.5 14 2M12 4l1.5 1.5M10.5 5.5 12 7M7 12a3 3 0 1 1 0-6 3 3 0 0 1 0 6z',
  repo: 'M4 13.5A1.5 1.5 0 0 1 5.5 12H13V2H5.5A1.5 1.5 0 0 0 4 3.5zm0 0A1.5 1.5 0 0 0 5.5 15H13v-3',
  branch: 'M5 5v6M5 5a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zm0 6a1.5 1.5 0 1 0 0 3 1.5 1.5 0 0 0 0-3zm6-4a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zm0 0c0 2.5-6 1.5-6 4',
  flask: 'M6 2h4M7 2v4l-3.5 6.2A1.2 1.2 0 0 0 4.6 14h6.8a1.2 1.2 0 0 0 1.1-1.8L9 6V2M5.5 10h5',
  back: 'M10 3 5 8l5 5',
  menu: 'M2.5 4.5h11M2.5 8h11M2.5 11.5h11',
  logout: 'M6 14H3.5A1.5 1.5 0 0 1 2 12.5v-9A1.5 1.5 0 0 1 3.5 2H6M10.5 11 14 8l-3.5-3M14 8H6',
  copy: 'M6 6h7.5v7.5H6zM3.5 10H2.5V2.5H10v1',
  download: 'M8 2v8M4.5 7 8 10.5 11.5 7M3 13.5h10',
  external: 'M6 3H3v10h10v-3M9 3h4v4M13 3 7.5 8.5',
  redo: 'M13 8a5 5 0 1 1-1.5-3.6M13 2v3h-3',
  panel: 'M2.5 3h11v10h-11zM10 3v10',
  sidebar: 'M2.5 3h11v10h-11zM6 3v10',
  file: 'M4 2.5h5l3 3v8H4zM9 2.5V5.5h3',
  code: 'M5.5 5 2.5 8l3 3M10.5 5l3 3-3 3M9 3.5l-2 9',
  down: 'M8 3v10M4 9l4 4 4-4',
  chev: 'M4 6l4 4 4-4',
  lock: 'M3.5 7h9v6.5h-9zM5.5 7V5a2.5 2.5 0 0 1 5 0v2',
  up: 'M8 13V3.5M4 7.5l4-4 4 4',
  check: 'M3.5 8.5l3 3 6-7',
  search: 'M7 11.5a4.5 4.5 0 1 1 0-9 4.5 4.5 0 0 1 0 9zM10.5 10.5 14 14',
  model: 'M3 3h10v10H3zM6 6h4v4H6z',
  term: 'M4 5l3 3-3 3M8.5 11H12',
  more: 'M3.5 8h.01M8 8h.01M12.5 8h.01',
  x: 'M4 4l8 8M12 4l-8 8',
  edit: 'M11.5 2.5l2 2L5.5 12.5H3.5v-2z',
  left: 'M10 3.5L5.5 8 10 12.5',
  right: 'M6 3.5L10.5 8 6 12.5',
  expand: 'M9.5 2.5H13.5v4M6.5 13.5H2.5v-4M13.5 2.5l-4.5 4.5M2.5 13.5l4.5-4.5',
}
defineProps<{ name: keyof typeof PATHS }>()
</script>

<template>
  <svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><path :d="PATHS[name]" /></svg>
</template>

<style scoped>
.icon { width: 16px; height: 16px; flex: none; fill: none; stroke: currentColor; stroke-width: 1.4; stroke-linecap: round; stroke-linejoin: round; }
</style>
