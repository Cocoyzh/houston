// 和后端的契约。字段对应 backend/app/schemas/task.py 的 TaskRead / TaskPage，
// 事件对应 backend/app/api/events.py 的 _format_event（类型只在 data.type 里，没有 SSE event 字段）。

export type TaskStatus = 'pending' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'dead'
// 漏了 dead 的话，详情页会把它当成还在跑，一直重连事件流
export const TERMINAL: readonly TaskStatus[] = ['succeeded', 'failed', 'cancelled', 'dead']

export interface Task {
  id: string
  title: string
  prompt: string
  executor_type: 'mock' | 'rove' | 'pi'
  test_command: string | null
  repo_url: string | null
  ref: string | null // 用户填的分支（P0.5），null = 默认分支；更早的任务没记
  commit_sha: string | null
  llm_key_id: string | null // 删掉 key 后变成 null
  llm_model: string | null
  status: TaskStatus
  cancel_requested: boolean
  attempt: number
  turn: number // 多轮对话（P0.5）：当前第几轮
  archived_at: string | null
  started_at: string | null
  finished_at: string | null
  created_at: string
  updated_at: string
  trace_url: string | null
}

export interface TaskPage {
  items: Task[]
  next_cursor: string | null
}

export interface TaskEvent {
  seq: number
  type: string
  attempt: number
  message: string | null
  payload: unknown
  created_at: string
}

export interface RepoSummary {
  repo_url: string | null
  task_count: number
  last_task_at: string
  last_ref: string | null // 这个仓库最近一个任务用的分支和测试命令（P0.5），新建时默认填上
  last_test_command: string | null
}

/** 一轮对话（backend TurnRead）。status / finished_at 只在下一轮开始时才写，当前这一轮看 Task 本身 */
export interface Turn {
  turn: number
  prompt: string
  test_command: string | null
  llm_key_id: string | null
  llm_model: string | null
  first_attempt: number
  status: TaskStatus | null
  finished_at: string | null
  created_at: string
}

export interface TurnCreate {
  prompt: string
  llm_key_id?: string
  llm_model?: string
  test_command?: string | null // 不传 = 沿用上一轮；null = 这一轮不跑测试
}

/** 测试结果摘要（backend app/worker/test_results.py）。结论只看退出码，counts 只是认出来的 pytest 计数 */
export interface TestResult {
  command: string
  outcome: 'passed' | 'failed' | 'timeout' | 'error'
  exit_code: number | null
  status: string
  duration_s: number
  counts: Record<string, number> | null
}

export type ArtifactName = 'patch' | 'turn_patch' | 'test_output' | 'test_result'

/** 项目筛选：null = 全部，NO_REPO = 未关联仓库，其余是 repo_url */
export const NO_REPO = Symbol('no-repo')
export type RepoFilter = string | typeof NO_REPO | null

export interface TaskCreate {
  title: string
  prompt: string
  executor_type: 'mock' | 'rove' | 'pi'
  repo_url?: string
  ref?: string
  test_command?: string
  llm_key_id?: string
  llm_model?: string
}

export interface User {
  id: string
  username: string
}

interface TokenCounts {
  model: string
  calls: number
  input_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
  output_tokens: number
}
// 成本是字符串：后端用精确小数，这里只在显示时转成数字
export interface UsageReport {
  start: string
  end: string
  tz: string
  items: (TokenCounts & { day: string; cost_usd: string; unpriced_calls: number })[]
}
export type TaskUsageRow = TokenCounts & { attempt: number; cost_usd: string | null }

export interface ApiKey {
  id: string
  name: string
  prefix: string
  created_at: string
  revoked_at: string | null
}

export interface LlmProvider {
  id: string
  name: string
  models: string[] // 只是输入建议
}
export interface LlmKey {
  id: string
  name: string
  provider: string
  model: string
  fast_model: string | null
  max_tokens_per_task: number | null // null = 不限
  key_hint: string // 末四位。完整的 key 后端从不返回
  created_at: string
  updated_at: string
}
type LlmKeyBody = Pick<LlmKey, 'name' | 'model' | 'fast_model' | 'max_tokens_per_task'>

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message)
  }
}

const BASE = '/api' // 经 Vite proxy（开发）或 nginx（生产）转发，浏览器看来始终同源

/** 登录过期或没登录时调用，由 main.ts 注册成"跳到登录页" */
let onUnauthorized: () => void = () => {}
export function setUnauthorizedHandler(fn: () => void) {
  onUnauthorized = fn
}

// 凭证是 HttpOnly Cookie，浏览器自动带上，这里和 EventSource 都不用管
async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(BASE + path, init)
  if (!r.ok) {
    // 登录接口自己的 401 是"密码错"，留在登录页显示
    if (r.status === 401 && path !== '/auth/login') onUnauthorized()
    let detail: unknown = r.statusText
    try {
      detail = (await r.json()).detail ?? detail
    } catch {
      /* 非 JSON 错误体 */
    }
    // 422 的 detail 是数组（Pydantic 的逐字段错误），统一转成字符串展示
    const text = Array.isArray(detail) ? detail.map((d) => `${d.loc?.at(-1) ?? ''}：${d.msg}`).join('；') : String(detail)
    throw new ApiError(r.status, text)
  }
  if (r.status === 204) return undefined as T
  return r.json() as Promise<T>
}

function postJson<T>(path: string, body: unknown, headers: Record<string, string> = {}) {
  return request<T>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...headers },
    body: JSON.stringify(body),
  })
}

export const api = {
  me() {
    return request<User>('/auth/me')
  },
  login(username: string, password: string) {
    return postJson<unknown>('/auth/login', { username, password })
  },
  register(username: string, password: string) {
    return postJson<User>('/auth/register', { username, password })
  },
  logout() {
    return request<void>('/auth/logout', { method: 'POST' })
  },
  /** 项目 = 仓库（backend/app/api/repos.py）。repo_url 为 null 的一行是"未关联仓库"。 */
  listRepos() {
    return request<RepoSummary[]>('/repos')
  },
  listTasks(opts: { before?: string | null; status?: TaskStatus | null; repo?: RepoFilter; archived?: boolean } = {}) {
    const q = new URLSearchParams()
    if (opts.before) q.set('before', opts.before)
    if (opts.archived) q.set('archived', 'true')
    if (opts.status) q.set('status', opts.status) // 后端已支持 ?status= 筛选（tasks.py list_tasks）
    // 筛选和翻页必须带同一组参数：游标只编码位置，不记得筛选条件
    if (opts.repo === NO_REPO) q.set('no_repo', 'true')
    else if (opts.repo) q.set('repo_url', opts.repo)
    const qs = q.toString()
    return request<TaskPage>(`/tasks${qs ? `?${qs}` : ''}`)
  },
  getTask(id: string) {
    return request<Task>(`/tasks/${id}`)
  },
  updateTask(id: string, body: { title: string }) {
    return request<Task>(`/tasks/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
  },
  /** key：同一份需求重复提交（比如超时后再点一次）时，后端返回已经建好的任务，不会建出两个 */
  createTask(body: TaskCreate, key: string) {
    return postJson<Task>('/tasks', body, { 'Idempotency-Key': key })
  },
  cancelTask(id: string) {
    return request<Task>(`/tasks/${id}/cancel`, { method: 'POST' })
  },
  listTurns(id: string) {
    return request<Turn[]>(`/tasks/${id}/turns`)
  },
  /** 追问：在已结束的任务上开始新的一轮。key 的作用和 createTask 一样：重试不会开出两轮 */
  createTurn(id: string, body: TurnCreate, key: string) {
    return postJson<Task>(`/tasks/${id}/turns`, body, { 'Idempotency-Key': key })
  },
  archiveTask(id: string) {
    return request<Task>(`/tasks/${id}/archive`, { method: 'POST' })
  },
  unarchiveTask(id: string) {
    return request<Task>(`/tasks/${id}/unarchive`, { method: 'POST' })
  },
  deleteTask(id: string) {
    return request<void>(`/tasks/${id}`, { method: 'DELETE' })
  },
  changePassword(current_password: string, new_password: string) {
    return postJson<unknown>('/auth/password', { current_password, new_password })
  },
  taskUsage(id: string) {
    return request<TaskUsageRow[]>(`/tasks/${id}/usage`)
  },
  /** 最近 days 天（含今天），按 tz 的日历分天 */
  dailyUsage(days: number, tz: string) {
    const day = (d: Date) => d.toLocaleDateString('en-CA', { timeZone: tz }) // en-CA 的格式正好是 YYYY-MM-DD
    const start = new Date()
    start.setDate(start.getDate() - days + 1)
    return request<UsageReport>(`/usage/daily?${new URLSearchParams({ tz, start: day(start), end: day(new Date()) })}`)
  },
  listApiKeys() {
    return request<ApiKey[]>('/auth/api-keys')
  },
  createApiKey(name: string) {
    return postJson<ApiKey & { key: string }>('/auth/api-keys', { name })
  },
  revokeApiKey(id: string) {
    return request<void>(`/auth/api-keys/${id}`, { method: 'DELETE' })
  },
  llmProviders() {
    return request<LlmProvider[]>('/llm/providers')
  },
  llmKeys() {
    return request<LlmKey[]>('/llm/keys')
  },
  createLlmKey(body: LlmKeyBody & { provider: string; api_key: string }) {
    return postJson<LlmKey>('/llm/keys', body)
  },
  /** api_key 为 null = 沿用已保存的 */
  updateLlmKey(id: string, body: LlmKeyBody & { api_key: string | null }) {
    return request<LlmKey>(`/llm/keys/${id}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  },
  deleteLlmKey(id: string) {
    return request<void>(`/llm/keys/${id}`, { method: 'DELETE' })
  },
  /** 产物是纯文本；还没生成时后端回 404，这里返回 null。turn：第几轮的（不传是最近一次 attempt 的） */
  async getArtifact(id: string, name: ArtifactName, turn?: number): Promise<string | null> {
    const r = await fetch(this.artifactUrl(id, name, turn))
    if (r.status === 404) return null
    if (!r.ok) throw new ApiError(r.status, r.statusText)
    return r.text()
  },
  artifactUrl(id: string, name: ArtifactName, turn?: number) {
    return `${BASE}/tasks/${id}/artifacts/${name}${turn ? `?turn=${turn}` : ''}`
  },
  /** after：手动重连时的续传起点。EventSource 自动重连会带 Last-Event-ID 头，新建的 EventSource 不会，只能走查询参数。 */
  eventsUrl(id: string, after = 0) {
    return `${BASE}/tasks/${id}/events${after > 0 ? `?after=${after}` : ''}`
  },
}
