// 产物解析：patch（unified diff）→ 文件/hunk/行；测试输出 → 通过/失败摘要。
// 只产出结构化数据，渲染一律走 {{ }}，不拼 HTML。

export interface DiffLine {
  kind: 'ctx' | 'add' | 'del' | 'meta'
  oldNo: number | null
  newNo: number | null
  text: string
}
export interface DiffHunk {
  header: string // @@ 之后的函数/上下文提示
  oldStart: number
  newStart: number
  lines: DiffLine[]
}
export interface DiffFile {
  path: string
  oldPath: string | null // 改名时有值
  status: 'modified' | 'added' | 'deleted' | 'renamed'
  binary: boolean
  add: number
  del: number
  hunks: DiffHunk[]
}

const HUNK_RE = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@ ?(.*)$/

export function parseDiff(patch: string): DiffFile[] {
  const files: DiffFile[] = []
  let file: DiffFile | null = null
  let hunk: DiffHunk | null = null
  let oldNo = 0
  let newNo = 0

  for (const line of patch.split('\n')) {
    if (line.startsWith('diff --git ')) {
      const m = line.match(/^diff --git a\/(.+) b\/(.+)$/)
      file = { path: m?.[2] ?? line.slice(11), oldPath: null, status: 'modified', binary: false, add: 0, del: 0, hunks: [] }
      files.push(file)
      hunk = null
      continue
    }
    if (!file) continue
    if (!hunk) {
      // 文件头部区域（diff --git 和第一个 @@ 之间）
      if (line.startsWith('new file mode')) file.status = 'added'
      else if (line.startsWith('deleted file mode')) file.status = 'deleted'
      else if (line.startsWith('rename from ')) {
        file.status = 'renamed'
        file.oldPath = line.slice(12)
      } else if (line.startsWith('Binary files')) file.binary = true
    }
    const h = line.match(HUNK_RE)
    if (h) {
      oldNo = +h[1]
      newNo = +h[2]
      hunk = { header: h[3], oldStart: oldNo, newStart: newNo, lines: [] }
      file.hunks.push(hunk)
      continue
    }
    if (!hunk) continue
    if (line.startsWith('+')) {
      hunk.lines.push({ kind: 'add', oldNo: null, newNo: newNo++, text: line.slice(1) })
      file.add++
    } else if (line.startsWith('-')) {
      hunk.lines.push({ kind: 'del', oldNo: oldNo++, newNo: null, text: line.slice(1) })
      file.del++
    } else if (line.startsWith('\\')) {
      hunk.lines.push({ kind: 'meta', oldNo: null, newNo: null, text: line.slice(2) }) // \ No newline at end of file
    } else if (line.startsWith(' ')) {
      hunk.lines.push({ kind: 'ctx', oldNo: oldNo++, newNo: newNo++, text: line.slice(1) })
    }
    // 其余（patch 末尾的空行）忽略
  }
  return files
}

export interface TestSummary {
  ok: boolean | null // null = 看不出来
  label: string
}

/** 认 unittest / pytest 的汇总行；认不出来就只看退出码（后端在输出开头写了 "# exited with code N"）。 */
export function summarizeTests(out: string): TestSummary {
  const exit = out.match(/^# exited with code (-?\d+)/m)
  const code = exit ? +exit[1] : null

  const ran = out.match(/^Ran (\d+) tests? in/m) // unittest
  if (ran) {
    const n = +ran[1]
    if (/^OK\b/m.test(out)) return { ok: true, label: `测试通过 ${n}/${n}` }
    const f = out.match(/^FAILED \((.+)\)/m)
    if (f) {
      const bad = [...f[1].matchAll(/(?:failures|errors)=(\d+)/g)].reduce((s, m) => s + +m[1], 0)
      return { ok: false, label: `测试失败 ${n - bad}/${n} 通过` }
    }
  }
  const passed = out.match(/(\d+) passed/) // pytest
  const failed = out.match(/(\d+) (?:failed|errors?)/)
  if (passed || failed) {
    const p = passed ? +passed[1] : 0
    const fl = failed ? +failed[1] : 0
    return fl ? { ok: false, label: `测试失败 ${p}/${p + fl} 通过` } : { ok: true, label: `测试通过 ${p}/${p}` }
  }
  if (code !== null) return code === 0 ? { ok: true, label: '测试命令成功（退出码 0）' } : { ok: false, label: `测试命令失败（退出码 ${code}）` }
  return { ok: null, label: '测试结果未知' }
}
