<script setup lang="ts">
// 仓库选择（P0.5）：最近用过的仓库（GET /repos）+ 粘贴新地址 + 不用仓库。
// 分支和测试命令放在弹层里，按仓库记住：选了仓库，就填上这个仓库最近一个任务用的（/repos 的 last_ref / last_test_command）
import { computed, nextTick, ref } from 'vue'
import type { RepoSummary } from '../api'
import { ago, repoName } from '../format'
import { t } from '../i18n'
import { draft, repos } from '../store'
import Icon from './Icon.vue'
import Popover from './Popover.vue'

const open = defineModel<boolean>('open', { default: false })
const query = ref('')
const pasted = ref('')
const search = ref<HTMLInputElement | null>(null)

const list = computed(() => {
  const q = query.value.trim().toLowerCase()
  return repos.value.filter((r): r is RepoSummary & { repo_url: string } => !!r.repo_url && (!q || r.repo_url.toLowerCase().includes(q)))
})
const host = (url: string) => url.replace(/^https?:\/\//, '').replace(/\.git$/, '')

function pick(url: string) {
  draft.repo_url = url
  const r = repos.value.find((x) => x.repo_url === url)
  draft.ref = r?.last_ref ?? ''
  draft.test_command = r?.last_test_command ?? ''
}
function none() {
  Object.assign(draft, { repo_url: '', ref: '' })
  open.value = false
}
function usePasted() {
  const url = pasted.value.trim()
  if (!/^https:\/\/.+/.test(url)) return
  pick(url)
  pasted.value = ''
}
async function toggle() {
  open.value = !open.value
  if (open.value) {
    await nextTick()
    search.value?.focus()
  }
}
</script>

<template>
  <Popover v-model="open" :width="400">
    <template #trigger>
      <button type="button" class="chip" :aria-expanded="open" @click="toggle">
        <Icon name="repo" />
        <span>{{ draft.repo_url ? repoName(draft.repo_url) : t('不用仓库') }}</span>
        <span v-if="draft.repo_url" class="mono">{{ draft.ref || t('默认分支') }}</span>
        <Icon name="chev" />
      </button>
    </template>

    <div v-if="repos.some((r) => r.repo_url)" class="search">
      <Icon name="search" />
      <input ref="search" v-model="query" class="input" :placeholder="t('搜索仓库')" :aria-label="t('搜索仓库')" />
    </div>
    <div v-if="list.length" class="h">{{ t('最近用过') }}</div>
    <div class="opts">
      <button v-for="r in list" :key="r.repo_url" type="button" :class="['opt', { sel: r.repo_url === draft.repo_url }]" @click="pick(r.repo_url)">
        <Icon v-if="r.repo_url === draft.repo_url" name="check" /><span v-else />
        <span>{{ repoName(r.repo_url) }}<small>{{ host(r.repo_url) }}</small></span>
        <span class="r">{{ ago(r.last_task_at) }}</span>
      </button>
    </div>

    <template v-if="draft.repo_url">
      <label class="row"><span>{{ t('分支') }}</span><input v-model="draft.ref" class="input mono" spellcheck="false" :placeholder="t('默认分支')" /></label>
      <label class="row"><span>{{ t('测试命令') }}</span><input v-model="draft.test_command" class="input mono" spellcheck="false" :placeholder="t('不跑测试')" /></label>
      <p class="note">{{ t('分支和测试命令按仓库记住，下次选这个仓库时自动填上') }}</p>
    </template>

    <div class="h">{{ t('其他') }}</div>
    <form class="row" @submit.prevent="usePasted">
      <input v-model="pasted" class="input mono" type="url" pattern="https://.+" spellcheck="false" :placeholder="t('粘贴新仓库地址 https://…')" :aria-label="t('粘贴新仓库地址 https://…')" />
      <button class="btn small" :disabled="!/^https:\/\/.+/.test(pasted.trim())">{{ t('使用') }}</button>
    </form>
    <button type="button" :class="['opt', { sel: !draft.repo_url }]" @click="none">
      <Icon v-if="!draft.repo_url" name="check" /><span v-else />
      <span>{{ t('不用仓库') }}<small class="sans">{{ t('在空工作区里跑，适合写脚本、查资料') }}</small></span><span />
    </button>
    <div class="opt dis">
      <span /><span>{{ t('连接 GitHub') }}<small class="sans">{{ t('列出你的仓库，支持私有仓库、推分支、开 PR') }}</small></span><span class="r">{{ t('即将支持') }}</span>
    </div>
  </Popover>
</template>

<style scoped>
.search { position: relative; }
.search .icon { position: absolute; left: 9px; top: 8px; color: var(--muted); }
.input { height: 32px; font-size: 13px; background: var(--surface-2); }
.search .input { padding-left: 30px; }
.h { font-size: 12px; color: var(--muted); padding: 10px 6px 4px; }
.opts { max-height: 220px; overflow-y: auto; }
.opt { width: 100%; display: grid; grid-template-columns: 16px minmax(0, 1fr) auto; gap: 8px; align-items: center; padding: 6px; border: 0; border-radius: var(--r-sm); background: none; color: var(--fg); font: 13px/20px var(--sans); text-align: left; cursor: pointer; }
.opt:hover { background: var(--hover); }
.opt.sel { background: var(--surface-2); }
.opt.dis { cursor: default; color: var(--muted); }
.opt.dis:hover { background: none; }
small { display: block; color: var(--muted); font: 11.5px/16px var(--mono); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
small.sans { font-family: var(--sans); }
.r { font-size: 11.5px; color: var(--muted); white-space: nowrap; }
.row { display: flex; align-items: center; gap: 6px; padding: 4px 6px; }
.row > span { flex: none; width: 60px; font-size: 12px; color: var(--muted); }
.row .input { height: 28px; font-size: 12px; }
.note { margin: 2px 6px 0; font-size: 11.5px; line-height: 16px; color: var(--muted); }
</style>
