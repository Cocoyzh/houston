import { ApiError } from './api'
import { t } from './i18n'

export function ago(s: string | null): string {
  if (!s) return '—'
  const sec = Math.max(0, (Date.now() - new Date(s).getTime()) / 1000)
  if (sec < 60) return t('刚刚')
  if (sec < 3600) return t('{n} 分钟前', { n: Math.floor(sec / 60) })
  if (sec < 86400) return t('{n} 小时前', { n: Math.floor(sec / 3600) })
  return t('{n} 天前', { n: Math.floor(sec / 86400) })
}

export function duration(start: string | null, end: string | null): string {
  if (!start) return '—'
  const ms = (end ? new Date(end).getTime() : Date.now()) - new Date(start).getTime()
  const s = Math.max(0, Math.round(ms / 1000))
  if (s < 60) return `${s}s`
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`
}

export const clock = (s: string) => new Date(s).toLocaleTimeString([], { hour12: false })
export const full = (s: string | null) => (s ? new Date(s).toLocaleString([], { hour12: false }) : '—')
export const short = (id: string) => id.slice(0, 8)

/** https://github.com/acme/repo → acme/repo */
export const repoName = (url: string) => url.replace(/^https:\/\/(www\.)?github\.com\//, '').replace(/^https:\/\//, '').replace(/\.git$/, '')

export const num = (n: number) => n.toLocaleString('en-US')
/** 单次任务常常不到一美分，小额多留几位，否则全显示成 $0.00 */
export const usd = (n: number) => `$${n.toFixed(n > 0 && n < 1 ? 4 : 2)}`

const STATUS: Record<string, string> = {
  pending: '排队中', running: '执行中', succeeded: '成功', failed: '失败', cancelled: '已取消', dead: '已放弃',
}
/** 认不出的状态原样显示 */
export const statusLabel = (s: string) => (STATUS[s] ? t(STATUS[s]) : s)

/** 给用户看的错误说明：不出现 "Error:"、状态码和 JSON */
export function errText(e: unknown): string {
  if (!(e instanceof ApiError)) return t('连接不上服务器，请检查网络后重试')
  if (e.status === 429) return t('操作太频繁，请稍等一会儿再试')
  if (e.status === 404) return t('找不到这项内容，可能已被删除，或者你没有权限查看')
  if (e.message.startsWith('repository host unavailable')) return t('暂时连不上仓库所在的网站，请稍后重试')
  if (e.message === 'LLM key storage is not configured') return t('平台还没有配置密钥存储，请联系部署的人')
  if (e.message === 'LLM key required') return t('先在“设置 → 模型凭证”里添加一把 key，Agent 才能工作')
  if (e.message === 'LLM key not found') return t('这把 key 已经被删除，请换一把')
  if (e.message === 'LLM key name already used') return t('已经有一把同名的 key，换个名称')
  if (e.message.includes('does not look like an API key')) return t('这不像一个 API Key，请检查有没有复制完整')
  if (e.message.startsWith('model：') || e.message.startsWith('llm_model：') || e.message.startsWith('fast_model：')) return t('模型名里有不支持的字符')
  if (e.status >= 500) return t('服务暂时不可用，请稍后重试')
  if (e.message === 'repository not found or not accessible') return t('找不到这个仓库，或者它不是公开仓库')
  if (e.message.startsWith('ref not found')) return t('仓库里没有这个分支或标签')
  return e.message
}

/** 后端要求有标题；从需求的第一行生成，省得用户同一件事写两遍 */
export function titleFrom(prompt: string): string {
  const line = prompt.trim().split('\n')[0].replace(/^[#\-*\s]+/, '').trim() || t('新任务')
  const chars = [...line] // 按字符切，不会把 emoji 切成两半
  return chars.length > 60 ? chars.slice(0, 60).join('') + '…' : line
}
