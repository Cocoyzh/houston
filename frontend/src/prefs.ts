// 用户偏好和已读状态（P0.5），只存在这个浏览器里（localStorage）。换浏览器、清缓存就回到默认值。
// 已读放在前端是有意的简化：服务端已读状态延后（ROADMAP）。
import { reactive, ref, watch } from 'vue'

export type Theme = 'system' | 'light' | 'dark'
const P = 'houston.prefs'
interface Prefs { theme: Theme; notify: boolean; keyId: string; model: string; sideWidth: number; sideCollapsed: boolean; panelWidth: number }
const saved: Partial<Prefs> = JSON.parse(localStorage.getItem(P) ?? '{}')
const clamp = (v: unknown, min: number, max: number, fallback: number) =>
  typeof v === 'number' && Number.isFinite(v) ? Math.min(max, Math.max(min, Math.round(v))) : fallback
export const prefs = reactive<Prefs>({
  theme: 'system',
  notify: false,
  keyId: '',
  model: '',
  ...saved,
  sideWidth: clamp(saved.sideWidth, 180, 560, 264),
  sideCollapsed: saved.sideCollapsed === true,
  panelWidth: clamp(saved.panelWidth, 340, 1100, 520),
})
watch(prefs, () => localStorage.setItem(P, JSON.stringify(prefs)), { deep: true })

// 主题：最终落到 <html data-theme="light|dark">，CSS 只认这一个属性。index.html 里有一段同样的逻辑，避免首屏闪一下
const dark = matchMedia('(prefers-color-scheme: dark)')
function applyTheme() {
  const t = prefs.theme === 'system' ? (dark.matches ? 'dark' : 'light') : prefs.theme
  document.documentElement.dataset.theme = t
}
watch(() => prefs.theme, applyTheme, { immediate: true })
dark.addEventListener('change', applyTheme)

// ---- 已读 ----
// 第一次打开时之前结束的任务都算已读，否则老用户一进来全是未读
const S = 'houston.seen'
const SINCE = 'houston.seenSince'
if (!localStorage.getItem(SINCE)) localStorage.setItem(SINCE, new Date().toISOString())
const since = localStorage.getItem(SINCE)!
export const seen = ref<Record<string, string>>(JSON.parse(localStorage.getItem(S) ?? '{}'))
watch(seen, () => {
  // 只留最近 500 条，免得无限长
  const entries = Object.entries(seen.value).sort((a, b) => (a[1] < b[1] ? 1 : -1)).slice(0, 500)
  localStorage.setItem(S, JSON.stringify(Object.fromEntries(entries)))
}, { deep: true })

/** 结束了、结束时间晚于上次看它的时间 → 未读。看的时间用结束时间记，不用本机时钟，避免和服务器时间对不上 */
export function unread(t: { id: string; finished_at: string | null }): boolean {
  if (!t.finished_at) return false
  const at = seen.value[t.id] ?? since
  // 按时间比，不按字符串比：后端给的是 +00:00 结尾，toISOString 是 Z 结尾，字符串比较会错
  return Date.parse(t.finished_at) > Date.parse(at)
}
export function markSeen(t: { id: string; finished_at: string | null }) {
  if (t.finished_at && unread(t)) seen.value[t.id] = t.finished_at
}
