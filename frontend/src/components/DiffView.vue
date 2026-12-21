<script setup lang="ts">
import { computed, reactive } from 'vue'
import { t } from '../i18n'
import { parseDiff } from '../parse'

const props = defineProps<{ patch: string }>()
const files = computed(() => parseDiff(props.patch))
const collapsed = reactive<Record<string, boolean>>({})
const STATUS = { modified: '', added: '新增', deleted: '删除', renamed: '改名' }
</script>

<template>
  <div class="diff">
    <section v-for="f in files" :key="f.path" class="file">
      <button class="fhead" :aria-expanded="!collapsed[f.path]" @click="collapsed[f.path] = !collapsed[f.path]">
        <span class="chev">{{ collapsed[f.path] ? '▸' : '▾' }}</span>
        <span class="path mono">{{ f.path }}</span>
        <span v-if="f.oldPath" class="muted mono small">← {{ f.oldPath }}</span>
        <span v-if="STATUS[f.status]" class="tag">{{ t(STATUS[f.status]) }}</span>
        <span class="spacer" />
        <span class="stat mono"><span class="a">+{{ f.add }}</span> <span class="d">−{{ f.del }}</span></span>
      </button>
      <div v-if="!collapsed[f.path]" class="body">
        <p v-if="f.binary" class="note">{{ t('二进制文件，不显示内容') }}</p>
        <template v-for="(h, hi) in f.hunks" :key="hi">
          <!-- patch 只带改动前后各 3 行上下文；更多未改动的行不在 patch 里，展开需要存改动前的文件快照 -->
          <div class="hunk mono">
            <span class="gap">⋯</span>
            <span class="hctx">{{ h.header || t('第 {n} 行', { n: h.newStart }) }}</span>
          </div>
          <div v-for="(l, li) in h.lines" :key="li" :class="['ln', l.kind]">
            <span class="no">{{ l.oldNo ?? '' }}</span>
            <span class="no">{{ l.newNo ?? '' }}</span>
            <span class="sign">{{ l.kind === 'add' ? '+' : l.kind === 'del' ? '−' : '' }}</span>
            <span class="code">{{ l.text || ' ' }}</span>
          </div>
        </template>
      </div>
    </section>
  </div>
</template>

<style scoped>
.diff { display: grid; gap: 12px; }
.file { border-radius: var(--r-md); background: var(--bg); overflow: hidden; }
.fhead { width: 100%; display: flex; align-items: center; gap: 10px; padding: 7px 10px; background: var(--surface-2); border: 0; color: var(--fg); font: 12.5px/20px var(--sans); cursor: pointer; text-align: left; }
.chev { width: 12px; color: var(--muted); }
.path { font-weight: 500; overflow-wrap: anywhere; }
.small { font-size: 12px; }
.stat { font-size: 13px; } .stat .a { color: var(--ok); } .stat .d { color: var(--err); }
.body { overflow-x: auto; font: 12px/19px var(--mono); }
.tag { font-size: 11.5px; color: var(--muted); }
.hunk { display: flex; gap: 12px; align-items: center; background: var(--surface-2); color: var(--muted); padding: 2px 0; font-size: 12.5px; border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); }
.hunk:first-child { border-top: 0; }
.gap { width: 76px; text-align: center; flex: none; }
.hctx { white-space: pre; }
.ln { display: grid; grid-template-columns: 38px 38px 16px 1fr; min-width: max-content; }
.no { text-align: right; padding-right: 8px; color: var(--muted); user-select: none; }
.sign { text-align: center; user-select: none; }
.code { white-space: pre; padding-right: 16px; }
.ln.add { background: var(--ok-soft); color: var(--fg); } .ln.add .sign, .ln.add .no { color: var(--ok); }
.ln.del { background: var(--err-soft); color: var(--fg); } .ln.del .sign, .ln.del .no { color: var(--err-deep); }
.ln.meta { color: var(--muted); font-style: italic; }
.note { padding: 16px; margin: 0; color: var(--muted); }
</style>
