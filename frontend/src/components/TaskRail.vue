<script setup lang="ts">
// 左侧任务栏，常驻：切换任务、看设置时都不卸载，滚动位置和筛选自然保留。
// 分三组（P0.5）：运行中 / 等你回复（结束了、还没看过）/ 最近。已读记在这个浏览器里（prefs.ts）。
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, NO_REPO, TERMINAL, type RepoFilter, type Task } from '../api'
import { ago, errText, full, repoName, statusLabel } from '../format'
import { t } from '../i18n'
import { prefs, unread } from '../prefs'
import { focusComposer, loadRepos, railRefresh, repoFilter, repos, taskCache, toast, user } from '../store'
import Brand from './Brand.vue'
import Icon from './Icon.vue'

const route = useRoute()
const router = useRouter()
const NONE = NO_REPO.description! // <select> 的值只能是字符串
const repo = computed<RepoFilter>(() => (!repoFilter.value ? null : repoFilter.value === NONE ? NO_REPO : repoFilter.value))
const query = ref('')

const tasks = ref<Task[]>([])
const nextCursor = ref<string | null>(null)
const error = ref('')
const loaded = ref(false)
const switching = ref(false)
const loadingMore = ref(false)
let version = 0 // 筛选条件每变一次加一，用来丢掉旧条件的响应

const remember = (items: Task[]) => items.forEach((x) => taskCache.set(x.id, x))

async function refresh() {
  const v = version
  try {
    const page = await api.listTasks({ repo: repo.value })
    if (v !== version) return
    remember(page.items)
    notifyFinished(page.items)
    // 后面几页用户已经翻出来了，只更新最新的一页，其余原样接在后面
    const last = page.items.at(-1)
    const ids = new Set(page.items.map((x) => x.id))
    const keep = loaded.value && !switching.value && last && page.next_cursor
      ? tasks.value.filter((x) => !ids.has(x.id) && x.created_at < last.created_at) : []
    tasks.value = [...page.items, ...keep]
    if (!keep.length) nextCursor.value = page.next_cursor
    error.value = ''
  } catch (e) {
    if (v !== version) return
    error.value = errText(e)
    if (switching.value) tasks.value = [] // 留着旧条件的结果会让人误会
  }
  loaded.value = true
  switching.value = false
}

async function loadMore() {
  const v = version
  loadingMore.value = true
  try {
    const page = await api.listTasks({ before: nextCursor.value, repo: repo.value })
    if (v !== version) return
    remember(page.items)
    const ids = new Set(tasks.value.map((x) => x.id))
    tasks.value.push(...page.items.filter((x) => !ids.has(x.id)))
    nextCursor.value = page.next_cursor
  } catch (e) {
    error.value = errText(e)
  } finally {
    loadingMore.value = false
  }
}

// ---- 浏览器通知（P0.5）：任务从"进行中"变成结束时提醒。只在页面开着时有效：没有推送服务 ----
const lastStatus = new Map<string, string>()
function notifyFinished(items: Task[]) {
  for (const tk of items) {
    const before = lastStatus.get(tk.id)
    lastStatus.set(tk.id, tk.status)
    if (!before || TERMINAL.includes(before as Task['status']) || !TERMINAL.includes(tk.status)) continue
    // 正看着这个任务、页面在前台时不打扰
    if (!prefs.notify || typeof Notification === 'undefined' || Notification.permission !== 'granted') continue
    if (!document.hidden && route.params.id === tk.id) continue
    const n = new Notification(`${statusLabel(tk.status)} · ${tk.title}`, { body: tk.turn > 1 ? t('第 {n} 轮结束', { n: tk.turn }) : t('任务结束'), tag: tk.id })
    n.onclick = () => {
      window.focus()
      router.push(`/tasks/${tk.id}`)
      n.close()
    }
  }
}

watch(repo, () => {
  version++
  switching.value = true
  refresh()
})
watch(railRefresh, refresh) // 新建、取消、任务结束时立刻更新，不等下一次轮询

// 列表没有推送，用轮询。页面不可见时放慢：开了通知要靠它发现任务结束，没开就完全停下
let timer: number | undefined
let ticks = 0
onMounted(() => {
  refresh()
  timer = window.setInterval(() => {
    ticks++
    if (document.hidden && (!prefs.notify || ticks % 5)) return
    refresh()
    if (ticks % 5 === 0) loadRepos()
  }, 3000)
  window.addEventListener('keydown', onKey)
})
onUnmounted(() => {
  clearInterval(timer)
  window.removeEventListener('keydown', onKey)
})

// 搜索只在已经加载的任务里按标题找（后端还没有搜索接口），翻得越多找得越全
const visible = computed(() => {
  const q = query.value.trim().toLowerCase()
  return q ? tasks.value.filter((x) => x.title.toLowerCase().includes(q)) : tasks.value
})
const groups = computed(() => {
  const out = [
    { key: 'run', label: t('运行中'), items: [] as Task[] },
    { key: 'wait', label: t('等你回复'), items: [] as Task[] },
    { key: 'recent', label: t('最近'), items: [] as Task[] },
  ]
  for (const task of visible.value) {
    const active = task.status === 'running' || task.status === 'pending'
    out[active ? 0 : unread(task) ? 1 : 2].items.push(task)
  }
  return out.filter((g) => g.items.length)
})

const LAMP: Record<string, string> = { running: 'run', pending: '', succeeded: 'ok', failed: 'err', dead: 'err', cancelled: '' }
function sub(task: Task): string[] {
  const parts: string[] = []
  if (task.turn > 1) parts.push(t('第 {n} 轮', { n: task.turn }))
  if (task.status !== 'succeeded') parts.push(task.cancel_requested && task.status === 'running' ? t('正在取消') : statusLabel(task.status))
  if (!repo.value && task.repo_url) parts.push(repoName(task.repo_url))
  parts.push(ago(task.finished_at ?? task.created_at))
  return parts
}

// J / K 直接切到下一个、上一个任务，不用先回到列表
const list = ref<HTMLElement | null>(null)
async function onKey(e: KeyboardEvent) {
  const step = { j: 1, k: -1 }[e.key]
  if (!step || e.metaKey || e.ctrlKey || e.altKey || (e.target as HTMLElement).closest('input, textarea, select, dialog')) return
  const order = groups.value.flatMap((g) => g.items)
  const at = order.findIndex((x) => x.id === route.params.id)
  const next = order[at < 0 ? 0 : at + step]
  if (!next) return
  await router.push(`/tasks/${next.id}`)
  list.value?.querySelector('.row.on')?.scrollIntoView({ block: 'nearest' })
}

async function newTask() {
  await router.push('/')
  await nextTick()
  focusComposer.value++
}

// 侧栏行内重命名
const renamingId = ref<string | null>(null)
const renameDraft = ref('')
const renameInput = ref<HTMLInputElement[] | null>(null)
let savingRename = false

async function startRename(task: Task) {
  renamingId.value = task.id
  renameDraft.value = task.title
  await nextTick()
  const el = Array.isArray(renameInput.value) ? renameInput.value[0] : (renameInput.value as HTMLInputElement | null)
  el?.focus()
  el?.select()
}
function cancelRename() {
  renamingId.value = null
}
async function commitRename(task: Task) {
  if (renamingId.value !== task.id || savingRename) return
  const next = renameDraft.value.trim()
  if (!next || next === task.title) {
    renamingId.value = null
    return
  }
  savingRename = true
  try {
    const updated = await api.updateTask(task.id, { title: next })
    taskCache.set(updated.id, updated)
    tasks.value = tasks.value.map((x) => (x.id === updated.id ? updated : x))
    renamingId.value = null
  } catch (e) {
    toast(errText(e), true)
  } finally {
    savingRename = false
  }
}
</script>

<template>
  <div class="rail">
    <header>
      <RouterLink to="/" :aria-label="t('Houston 首页')"><Brand /></RouterLink>
      <button type="button" class="collapse-btn" :title="t('收起侧栏（⌘B）')" :aria-label="t('收起侧栏')" @click="prefs.sideCollapsed = true">
        <Icon name="sidebar" />
      </button>
    </header>
    <button class="btn wide" :title="t('快捷键 C')" @click="newTask"><span><Icon name="plus" />{{ t('新建任务') }}</span><kbd>C</kbd></button>
    <div class="filters">
      <input v-model="query" class="input" type="search" :placeholder="t('搜索任务标题')" :aria-label="t('搜索任务标题')" />
      <select v-model="repoFilter" class="input" :aria-label="t('按仓库筛选')">
        <option value="">{{ t('全部仓库') }}</option>
        <option v-for="r in repos" :key="r.repo_url ?? NONE" :value="r.repo_url ?? NONE">{{ r.repo_url ? repoName(r.repo_url) : t('无仓库') }}</option>
      </select>
    </div>
    <nav ref="list" :class="['list', { switching }]" :aria-label="t('任务')">
      <p v-if="error" class="error pad" role="alert">{{ error }}</p>
      <template v-if="!loaded"><div v-for="i in 4" :key="i" class="row"><span class="skel" :style="{ width: `${50 + i * 9}%`, height: '12px' }" /></div></template>
      <section v-for="g in groups" :key="g.key">
        <h2><span>{{ g.label }}</span><span>{{ g.items.length }}</span></h2>
        <RouterLink v-for="task in g.items" :key="task.id" :to="`/tasks/${task.id}`"
          :class="['row', { on: route.params.id === task.id, unread: g.key === 'wait' }]" :aria-current="route.params.id === task.id ? 'page' : undefined">
          <span class="top">
            <input v-if="renamingId === task.id" ref="renameInput" v-model="renameDraft" class="rename-in" maxlength="200" :aria-label="t('重命名')"
              @click.prevent.stop @keydown.enter.prevent="commitRename(task)" @keydown.esc.prevent="cancelRename" @blur="commitRename(task)" />
            <template v-else>
              <span class="t" :title="task.title">{{ task.title }}</span>
              <button type="button" class="edit-btn" :title="t('重命名')" :aria-label="t('重命名')" @click.prevent.stop="startRename(task)"><Icon name="edit" /></button>
              <span v-if="g.key === 'wait'" class="dot" :title="t('有新结果，还没看')" />
              <span :class="['lamp', LAMP[task.status]]" :title="statusLabel(task.status)" />
            </template>
          </span>
          <span class="sub" :title="full(task.finished_at ?? task.created_at)"><span v-for="(p, i) in sub(task)" :key="i" :class="{ bad: i === (task.turn > 1 ? 1 : 0) && (task.status === 'failed' || task.status === 'dead') }">{{ p }}</span></span>
        </RouterLink>
      </section>
      <p v-if="loaded && !visible.length && !error" class="pad muted">{{ query || repoFilter ? t('没有符合条件的任务') : t('提交的任务会出现在这里') }}</p>
      <button v-if="nextCursor" class="btn more" :disabled="loadingMore" @click="loadMore">{{ loadingMore ? t('加载中…') : t('加载更早的任务') }}</button>
    </nav>
    <footer>
      <RouterLink to="/archived" class="foot" active-class="on">{{ t('已归档') }}</RouterLink>
      <RouterLink to="/usage" class="foot" active-class="on">{{ t('用量') }}</RouterLink>
      <RouterLink to="/settings" class="foot" active-class="on"><span>{{ t('设置') }}</span><span class="muted small">{{ user?.username }}</span></RouterLink>
    </footer>
  </div>
</template>

<style scoped>
.rail { display: flex; flex-direction: column; min-height: 0; height: 100%; }
header { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 14px 12px 10px 16px; }
header a:hover { text-decoration: none; }
.collapse-btn { width: 28px; height: 28px; padding: 0; border: 0; border-radius: var(--r-sm); background: transparent; color: var(--fg-2); display: grid; place-items: center; cursor: pointer; flex: none; transition: background .12s, color .12s; }
.collapse-btn:hover { background: var(--hover); color: var(--fg); }
.wide { margin: 2px 12px 10px; justify-content: space-between; background: var(--bg); }
.wide:hover:not(:disabled) { background: var(--surface); }
.wide > span { display: inline-flex; align-items: center; gap: 8px; }
kbd { font: 11px/16px var(--mono); color: var(--muted); }
.filters { display: flex; gap: 6px; padding: 0 12px 6px; min-width: 0; }
.filters .input { min-width: 0; height: 32px; padding: 0 10px; font-size: 13px; background: var(--side-2); }
.filters select { flex: 0 1 100px; min-width: 68px; cursor: pointer; text-overflow: ellipsis; }
option { background: var(--bg); color: var(--fg); }
.list { flex: 1; min-height: 0; overflow-y: auto; padding: 4px 8px 12px; transition: opacity .12s; }
.list.switching { opacity: .5; }
h2 { display: flex; justify-content: space-between; margin: 0; padding: 12px 8px 4px; font-size: 12px; line-height: 18px; color: var(--muted); font-weight: 400; }
.row { display: block; padding: 8px 10px 9px; border-radius: var(--r-md); color: var(--fg); min-width: 0; }
a.row:hover { background: var(--hover); text-decoration: none; }
a.row:focus-visible { outline-offset: -3px; }
/* 选中的任务和右边的内容区同色，向右伸出去和它连在一起 */
a.row.on { background: var(--bg); border-radius: var(--r-md) 0 0 var(--r-md); margin-right: -8px; }
.top { display: flex; align-items: center; gap: 6px; }
.t { flex: 1; min-width: 0; font-size: 13.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.edit-btn { display: none; width: 20px; height: 20px; padding: 0; border: 0; border-radius: var(--r-sm); background: transparent; color: var(--muted); place-items: center; cursor: pointer; flex: none; }
.edit-btn .icon { width: 13px; height: 13px; }
.row:hover .edit-btn, .edit-btn:focus-visible { display: grid; }
.edit-btn:hover { background: var(--hover); color: var(--fg); }
.rename-in { flex: 1; min-width: 0; height: 22px; padding: 0 5px; border: 0; border-radius: var(--r-sm); background: var(--surface); color: var(--fg); font: 600 13px/22px var(--sans); box-shadow: 0 0 0 1.5px var(--fg-2); outline: 0; }
.unread .t, .on .t { font-weight: 700; }
.dot { width: 6px; height: 6px; flex: none; background: var(--fg); }
.sub { display: flex; gap: 10px; min-width: 0; margin-top: 1px; overflow: hidden; font-size: 12px; line-height: 18px; color: var(--muted); white-space: nowrap; }
.sub span { overflow: hidden; text-overflow: ellipsis; }
.bad { color: var(--err); }
.pad { margin: 0; padding: 12px; font-size: 13px; }
.more { margin: 12px 8px 0; }
footer { padding: 8px 12px 14px; display: grid; gap: 2px; }
.foot { display: flex; align-items: center; justify-content: space-between; height: 32px; padding: 0 8px; border-radius: var(--r-sm); font-size: 13px; color: var(--fg-2); }
.foot:hover { background: var(--hover); color: var(--fg); text-decoration: none; }
.foot.on { background: var(--bg); color: var(--fg); font-weight: 700; }
.small { font-size: 12px; font-weight: 400; }
@media (max-width: 760px) { .collapse-btn { display: none; } .list { overflow: visible; } .row { padding: 11px 12px; } .filters .input { height: 40px; font-size: 16px; } }
</style>
