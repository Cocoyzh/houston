// 中英两种界面语言（P0.5）。写法：界面上的中文原样写进 t()，英文在 EN 里按中文原文查。
// 这样组件里读起来还是中文，漏翻的地方退回中文而不是显示一个 key；scripts/i18n-check.mjs 会列出漏翻的。
// 只翻译界面自己的文字。Agent 说的话、日志、文件名、后端原样返回的报错不翻。
import { ref, watch } from 'vue'
import { EN } from './i18n-en'

export type Locale = 'zh' | 'en'
const KEY = 'houston.locale'
export const locale = ref<Locale>(localStorage.getItem(KEY) === 'en' ? 'en' : 'zh')
watch(locale, (l) => {
  localStorage.setItem(KEY, l)
  document.documentElement.lang = l === 'en' ? 'en' : 'zh-CN'
}, { immediate: true })

/** t('第 {n} 轮', { n: 2 })。读了 locale.value，所以模板和 computed 里用会跟着语言切换 */
export function t(zh: string, vars?: Record<string, string | number>): string {
  let s = locale.value === 'en' ? (EN[zh] ?? zh) : zh
  if (vars) s = s.replace(/\{(\w+)\}/g, (_: string, k: string) => String(vars[k] ?? ''))
  return s
}
