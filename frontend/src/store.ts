// 跨页面共享的少量状态。换账号时整页刷新（见 App.vue、Login.vue），所以这里不用逐项清理。
import { reactive, ref } from 'vue'
import { t } from './i18n'
import { api, type LlmKey, type RepoSummary, type Task, type TaskEvent, type User } from './api'

export const user = ref<User | null>(null)

export const repos = ref<RepoSummary[]>([])
export async function loadRepos() {
  try {
    repos.value = await api.listRepos()
  } catch {
    /* 侧栏加载失败不影响主流程 */
  }
}

/** 模型 key 列表：输入框和设置页共用。null = 还没加载 */
export const llmKeys = ref<LlmKey[] | null>(null)
export async function loadLlmKeys() {
  try {
    llmKeys.value = await api.llmKeys()
  } catch {
    /* 加载失败不挡提交，真的需要 key 时后端会说 */
  }
}

/** 列表里已经有的任务数据：点进详情先用它画出来，不用对着空白等请求 */
export const taskCache = reactive(new Map<string, Task>())
/** 看过的任务的事件：再次打开时立刻画出来，只向后端要后面新增的 */
export const eventCache = new Map<string, TaskEvent[]>()
/** 左侧列表的仓库筛选：空 = 所有仓库。新建任务时用它预填仓库 */
export const repoFilter = ref('')
/** 加一就让左侧列表马上刷新 */
export const railRefresh = ref(0)

/** 还没提交的需求：切到别的页面再回来还在 */
export const draft = reactive({
  prompt: '',
  executor_type: 'pi' as 'rove' | 'pi',
  repo_url: '',
  ref: '',
  test_command: '',
  llm_key_id: '',
  llm_model: '',
})
/** 追问还没发出去的话，按任务分开存：切到别的任务再回来还在 */
export const followDrafts = reactive<Record<string, string>>({})
/** 加一就让输入框获得焦点 */
export const focusComposer = ref(0)

export const toasts = ref<{ id: number; text: string; bad: boolean }[]>([])
let toastId = 0
export function toast(text: string, bad = false) {
  const id = ++toastId
  toasts.value.push({ id, text, bad })
  window.setTimeout(() => (toasts.value = toasts.value.filter((t) => t.id !== id)), bad ? 6000 : 3000)
}

export interface Question { title: string; body: string; action: string }
export const question = ref<(Question & { answer: (yes: boolean) => void }) | null>(null)
/** 不可撤销的操作先问一句 */
export function ask(q: Question): Promise<boolean> {
  question.value?.answer(false)
  return new Promise((resolve) => {
    question.value = { ...q, answer: (yes) => { question.value = null; resolve(yes) } }
  })
}

export async function copy(text: string, done = t('已复制')) {
  try {
    await navigator.clipboard.writeText(text)
    toast(done)
  } catch {
    toast(t('浏览器不允许自动复制，请手动选中后复制'), true)
  }
}

/** 幂等 key：内容不变就一直用同一个，超时后重试不会建出两个 */
export const newIdempotencyKey = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, '0')).join('')
