// 列出界面里用了 t('中文') 但 src/i18n-en.ts 里没有英文的文字。用法：node scripts/i18n-check.mjs
// 只认字面量；t(变量) 的那几处（状态名、页签名等）在 EXTRA 里手动列出
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join } from 'node:path'

const EXTRA = [
  '排队中', '执行中', '成功', '失败', '已取消', '已放弃', // format.ts STATUS
  '已停止', 'worker 失联，重新排队', 'worker 失联，不再重试', // Attempts OUTCOME
  '连接中', '实时', '断线重连中', '已结束', // RecordPanel
  '账户', '偏好', '模型', 'API Keys', '跟随系统', '浅色', '深色', // Settings
  '新增', '删除', '改名', // DiffView
  '全部', '对话', '工具', '系统', '异常', // RawEvents
]
const files = []
const walk = (d) => readdirSync(d).forEach((f) => (statSync(join(d, f)).isDirectory() ? walk(join(d, f)) : /\.(vue|ts)$/.test(f) && files.push(join(d, f))))
walk('src')
const keys = new Set(EXTRA)
for (const f of files) for (const m of readFileSync(f, 'utf8').matchAll(/\bt\('((?:[^'\\]|\\.)+)'/g)) keys.add(m[1].replace(/\\'/g, "'"))
const en = readFileSync('src/i18n-en.ts', 'utf8')
const have = new Set([...en.matchAll(/'((?:[^'\\]|\\.)+)':/g)].map((m) => m[1].replace(/\\'/g, "'")))
const missing = [...keys].filter((k) => /[\u4e00-\u9fff]/.test(k) && !have.has(k))
const unused = [...have].filter((k) => !keys.has(k))
if (missing.length) console.log(`缺英文 ${missing.length} 条：\n` + missing.map((k) => `  '${k.replace(/'/g, "\\'")}': '',`).join('\n'))
if (unused.length) console.log(`没用到 ${unused.length} 条：\n` + unused.map((k) => `  ${k}`).join('\n'))
if (!missing.length && !unused.length) console.log(`i18n ok：${keys.size} 条`)
process.exitCode = missing.length ? 1 : 0
