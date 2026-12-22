<script setup lang="ts">
// 极简 Markdown：Agent 的回复里常见的那几种（段落、标题、列表、代码块、表格、`code`、**粗体**）。
// 先解析成结构再用 {{ }} 渲染——不生成 HTML 字符串、不用 v-html，Agent 输出里的 <script> 只会显示成文字。
import { computed } from 'vue'

const props = defineProps<{ text: string }>()

type Leaf = { t: 'text' | 'code'; v: string }
type Inline = Leaf | { t: 'b'; parts: Leaf[] }
type Block =
  | { k: 'p'; parts: Inline[] }
  | { k: 'h'; level: number; parts: Inline[] }
  | { k: 'ul' | 'ol'; items: Inline[][] }
  | { k: 'code'; v: string }
  | { k: 'table'; head: Inline[][]; rows: Inline[][][] }

function inlineCode(s: string): Leaf[] {
  const out: Leaf[] = []
  let last = 0
  for (const m of s.matchAll(/`([^`]+)`/g)) {
    if (m.index! > last) out.push({ t: 'text', v: s.slice(last, m.index) })
    out.push({ t: 'code', v: m[1] })
    last = m.index! + m[0].length
  }
  if (last < s.length) out.push({ t: 'text', v: s.slice(last) })
  return out
}

function inline(s: string): Inline[] {
  const out: Inline[] = []
  const re = /`([^`]+)`|\*\*((?:(?!\*\*).)+)\*\*/g
  let last = 0
  for (const m of s.matchAll(re)) {
    if (m.index! > last) out.push({ t: 'text', v: s.slice(last, m.index) })
    out.push(m[1] !== undefined ? { t: 'code', v: m[1] } : { t: 'b', parts: inlineCode(m[2]) })
    last = m.index! + m[0].length
  }
  if (last < s.length) out.push({ t: 'text', v: s.slice(last) })
  return out
}

const cells = (row: string) => row.trim().replace(/^\||\|$/g, '').split('|').map((c) => inline(c.trim()))

const blocks = computed<Block[]>(() => {
  const lines = props.text.replace(/\r/g, '').split('\n')
  const out: Block[] = []
  let para: string[] = []
  const flush = () => {
    if (para.length) out.push({ k: 'p', parts: inline(para.join('\n')) })
    para = []
  }
  for (let i = 0; i < lines.length; i++) {
    const l = lines[i]
    if (l.startsWith('```')) {
      flush()
      const buf: string[] = []
      while (++i < lines.length && !lines[i].startsWith('```')) buf.push(lines[i])
      out.push({ k: 'code', v: buf.join('\n') })
      continue
    }
    const h = l.match(/^(#{1,4})\s+(.*)$/)
    if (h) {
      flush()
      out.push({ k: 'h', level: h[1].length, parts: inline(h[2]) })
      continue
    }
    // 表格：| a | b | 下一行是 |---|---|
    if (l.trim().startsWith('|') && /^\s*\|?\s*:?-{3,}/.test(lines[i + 1] ?? '')) {
      flush()
      const head = cells(l)
      const rows: Inline[][][] = []
      i++
      while (i + 1 < lines.length && lines[i + 1].trim().startsWith('|')) rows.push(cells(lines[++i]))
      out.push({ k: 'table', head, rows })
      continue
    }
    const li = l.match(/^\s*([-*]|\d+\.)\s+(.*)$/)
    if (li) {
      flush()
      const kind = /\d/.test(li[1]) ? 'ol' : 'ul'
      const prev = out[out.length - 1]
      if (prev && prev.k === kind) prev.items.push(inline(li[2]))
      else out.push({ k: kind, items: [inline(li[2])] })
      continue
    }
    if (!l.trim()) flush()
    else para.push(l)
  }
  flush()
  return out
})
</script>

<template>
  <div class="md">
    <template v-for="(b, i) in blocks" :key="i">
      <pre v-if="b.k === 'code'" class="code">{{ b.v }}</pre>
      <div v-else-if="b.k === 'h'" :class="['h', `h${b.level}`]">
        <template v-for="(p, j) in b.parts" :key="j"><code v-if="p.t === 'code'">{{ p.v }}</code><b v-else-if="p.t === 'b'"><template v-for="(c, ci) in p.parts" :key="ci"><code v-if="c.t === 'code'">{{ c.v }}</code><template v-else>{{ c.v }}</template></template></b><template v-else>{{ p.v }}</template></template>
      </div>
      <component :is="b.k" v-else-if="b.k === 'ul' || b.k === 'ol'">
        <li v-for="(it, j) in b.items" :key="j">
          <template v-for="(p, k) in it" :key="k"><code v-if="p.t === 'code'">{{ p.v }}</code><b v-else-if="p.t === 'b'"><template v-for="(c, ci) in p.parts" :key="ci"><code v-if="c.t === 'code'">{{ c.v }}</code><template v-else>{{ c.v }}</template></template></b><template v-else>{{ p.v }}</template></template>
        </li>
      </component>
      <div v-else-if="b.k === 'table'" class="tbl">
        <table>
          <thead><tr><th v-for="(c, j) in b.head" :key="j"><template v-for="(p, k) in c" :key="k"><code v-if="p.t === 'code'">{{ p.v }}</code><b v-else-if="p.t === 'b'"><template v-for="(q, qi) in p.parts" :key="qi"><code v-if="q.t === 'code'">{{ q.v }}</code><template v-else>{{ q.v }}</template></template></b><template v-else>{{ p.v }}</template></template></th></tr></thead>
          <tbody><tr v-for="(r, j) in b.rows" :key="j"><td v-for="(c, k) in r" :key="k"><template v-for="(p, m) in c" :key="m"><code v-if="p.t === 'code'">{{ p.v }}</code><b v-else-if="p.t === 'b'"><template v-for="(q, qi) in p.parts" :key="qi"><code v-if="q.t === 'code'">{{ q.v }}</code><template v-else>{{ q.v }}</template></template></b><template v-else>{{ p.v }}</template></template></td></tr></tbody>
        </table>
      </div>
      <p v-else-if="b.k === 'p'">
        <template v-for="(p, j) in b.parts" :key="j"><code v-if="p.t === 'code'">{{ p.v }}</code><b v-else-if="p.t === 'b'"><template v-for="(c, ci) in p.parts" :key="ci"><code v-if="c.t === 'code'">{{ c.v }}</code><template v-else>{{ c.v }}</template></template></b><template v-else>{{ p.v }}</template></template>
      </p>
    </template>
  </div>
</template>

<style scoped>
.md { display: grid; gap: 8px; line-height: 22px; word-break: break-word; }
p { margin: 0; white-space: pre-wrap; }
.h { font-weight: 600; letter-spacing: -0.3px; margin-top: 4px; }
.h1, .h2 { font-size: 16px; } .h3, .h4 { font-size: 14.5px; }
ul, ol { margin: 0; padding-left: 20px; }
li { margin: 2px 0; }
code { font-family: var(--mono); font-size: 12.5px; background: var(--surface-2); border: 1px solid var(--line); border-radius: 4px; padding: 0 4px; }
b { font-weight: 600; }
.code { background: var(--surface-2); border-radius: var(--r-sm); padding: 10px 12px; overflow-x: auto; white-space: pre; font-size: 12.5px; }
.tbl { overflow-x: auto; }
table { border-collapse: collapse; font-size: 13px; }
th, td { border: 1px solid var(--line); padding: 4px 10px; text-align: left; }
th { background: var(--surface-2); font-weight: 500; }
td code, th code { border: 0; padding: 0 2px; }
</style>
