// 英文界面（P0.5）。键是界面上的中文原文，见 i18n.ts。漏翻的会退回中文：node scripts/i18n-check.mjs 列出来
export const EN: Record<string, string> = {
  // 状态
  '排队中': 'Queued', '执行中': 'Running', '成功': 'Succeeded', '失败': 'Failed', '已取消': 'Cancelled', '已放弃': 'Gave up',
  '已停止': 'Stopped', 'worker 失联，重新排队': 'Worker lost, requeued', 'worker 失联，不再重试': 'Worker lost, not retrying',
  '连接中': 'Connecting', '实时': 'Live', '断线重连中': 'Reconnecting', '已结束': 'Ended',
  '账户': 'Account', '偏好': 'Preferences', '模型': 'Model', '模型凭证': 'Model credentials', '跟随系统': 'System', '浅色': 'Light', '深色': 'Dark',
  '新增': 'added', '删除': 'Delete', '改名': 'renamed',
  '、': ', ',

  // 执行记录 / 航迹 / 原始事件
  '还没有 worker 执行过这个任务': 'No worker has run this task yet',
  '第 {n} 次执行': 'Attempt {n}', '{t} 开始': 'Started {t}', '，{t} 结束，用时 {d}': ', ended {t}, took {d}',
  '{n} 个检查点': '{n} checkpoints', '{n} 次执行': '{n} attempts', '检查点': 'Checkpoint', '航迹': 'Track',
  '空闲 {d}（压缩显示）': 'Idle {d} (compressed)', '（{d} 后）': ' ({d} later)',
  'worker 失联，{d} 后由另一个 worker 接手': 'Worker lost; another worker took over after {d}', 'worker 失联，等待接手': 'Worker lost, waiting for takeover',
  '每次执行': 'Attempts', '原始事件': 'Raw events', '{n} 条': '{n} events',
  '这个任务没有事件': 'This task has no events', '等待事件…': 'Waiting for events…',
  '全部': 'All', '对话': 'Chat', '工具': 'Tools', '系统': 'System', '异常': 'Errors',
  '搜索事件': 'Search events', '全部收起': 'Collapse all', '放大查看': 'Expand', '可读视图': 'Readable',
  '没有匹配的事件': 'No matching events', '关闭': 'Close',

  // 改动
  '范围': 'Scope', '累计': 'All turns', '累计（共 {n} 轮）': 'All turns ({n})', '第 {n} 轮': 'Turn {n}',
  '上一轮': 'Previous turn', '下一轮': 'Next turn', '{n} 个文件': '{n} files',
  '当前轮次结束后显示改动': 'Changes appear when this turn finishes',
  '这一轮没有改动代码': 'No code changes in this turn', '没有改动代码': 'No code changes',
  '复制 git apply 命令': 'Copy git apply command',
  '下载累计补丁': 'Download full patch', '测试输出': 'Test output', '二进制文件，不显示内容': 'Binary file, not shown', '第 {n} 行': 'line {n}',
  '退出码': 'exit code', '测试{r} 通过': 'Tests{r} passed', '测试{r} 未通过': 'Tests{r} failed', '测试超时': 'Tests timed out',
  '测试没跑成（退出码 {c}）': 'Tests did not run (exit code {c})',

  // 输入框
  '要 Agent 做什么': 'What should the agent do',
  '输入任务描述…': 'Describe the task…',
  '不跑测试': 'No tests', '测试命令': 'Test command', '留空不跑测试': 'Leave empty to skip tests',
  '⌘ Enter 提交': '⌘ Enter to submit', '开始执行': 'Start', '⌘ Enter 发送': '⌘ Enter to send', '发送': 'Send',
  '第 {n} 轮执行中…': 'Turn {n} running…', '继续对话…': 'Continue conversation…', '接着说': 'Reply',
  '会话内不可更改': 'Fixed for this session',
  '无仓库': 'No repository', '默认分支': 'default branch',
  '取消归档': 'Unarchive', '停止这一轮': 'Stop this turn',
  '选择模型': 'Choose model', '添加模型凭证': 'Add model credentials', '默认 {m}': 'default {m}',
  '不用仓库': 'No repository', '搜索仓库': 'Search repositories', '最近用过': 'Recent',
  '其他': 'Other', '粘贴新仓库地址 https://…': 'Paste a repository URL https://…', '使用': 'Use',
  '连接 GitHub': 'Connect GitHub', '即将支持': 'Coming soon',
  '分支': 'Branch',

  // 对话
  '工作区': 'workspace', '运行命令': 'Run', '读取': 'Read', '修改': 'Edit', '写入': 'Write', '搜索': 'Search', '查找': 'Find', '列目录': 'List', '执行 Python': 'Run Python', '更新计划': 'Update plan',
  '命令': 'Command', '代码': 'Code', '文件': 'File', '内容': 'Content', '参数': 'Arguments', '正在输出…': 'Streaming…', '正在深度思考…': 'Thinking…', '{n} 字': '{n} chars',
  '{a}/{b} 完成': '{a}/{b} done', '正在：': 'now: ', '记住': 'Remember', '回忆': 'Recall', '更新工作记忆': 'Update working memory', '调用 {name}': 'Call {name}',
  '使用模型 {m}': 'Using model {m}', 'Agent 启动': 'Agent started', '从检查点恢复': 'Resumed from checkpoint',
  '执行它的 worker 失联了，任务重新排队，稍后从检查点继续': 'The worker running it was lost. The task is requeued and will resume from a checkpoint',
  '多次失联，不再重试': 'Lost too many times, not retrying', '收到停止请求，正在停止沙箱…': 'Stop requested, stopping the sandbox…',
  '失联的 worker 又写来旧结果，已忽略': 'A lost worker sent a stale result; ignored', '执行失败': 'Failed',
  '{n} 个操作': '{n} steps', '{n} 个失败': '{n} failed', 'Agent 没有正常结束': 'The agent did not finish normally', 'Agent 正在工作…': 'The agent is working…',
  '你': 'You', '{d} 后': '{d} later', '排队中…': 'Queued…',

  // 结果卡片 / 详情页
  '本轮改了 {n} 个文件': 'Changed {n} files this turn', '本轮没有改动代码': 'No code changes this turn', '改了 {n} 个文件': 'Changed {n} files',
  '累计 +{a} −{d}，{n} 个文件': 'All turns +{a} −{d}, {n} files', '审查改动': 'Review changes', '查看测试输出': 'View test output',
  '复制 git apply': 'Copy git apply', '下载补丁': 'Download patch',
  '回到最新': 'Jump to latest', '右侧面板': 'Side panel', '关闭面板': 'Close panel',
  '停止这一轮？': 'Stop this turn?', 'Agent 会停下来。已经写好的改动保留，之后可以接着说。': 'The agent stops. Changes so far are kept and you can continue later.',
  '停止': 'Stop', '正在停止 Agent': 'Stopping the agent', '这一轮已经结束了': 'This turn has already ended',
  '替换没提交的需求？': 'Replace your unsent draft?', '输入框里还有一段没提交的内容，会被这个任务的需求覆盖。': 'The composer has an unsent draft. It will be replaced by this task\'s prompt.',
  '替换': 'Replace',
  '删除这个任务？': 'Delete this task?', '对话、改动和日志都会删掉，不能恢复。用量记录保留。': 'The conversation, changes and logs are deleted for good. Usage records are kept.',
  '已删除': 'Deleted', '返回任务列表': 'Back to tasks', '正在停止': 'Stopping', '连接断开，正在重连': 'Disconnected, reconnecting',
  '改动': 'Changes', '更多操作': 'More', '重命名': 'Rename', '运行记录': 'Run record', '修改后重跑': 'Edit and rerun', '已复制任务 ID': 'Task ID copied', '复制任务 ID': 'Copy task ID', '归档': 'Archive',
  '提交': 'Submitted', '结束': 'Ended', '起始提交': 'Base commit', '任务 ID': 'Task ID', '复制完整 ID': 'Copy full ID', '追踪': 'Trace',
  '在 Jaeger 中打开': 'Open in Jaeger',

  // 侧栏
  '第 {n} 轮结束': 'Turn {n} ended', '任务结束': 'Task ended', '运行中': 'Running', '等你回复': 'Waiting for you', '最近': 'Recent', '正在取消': 'Cancelling',
  'Houston 首页': 'Houston home', '快捷键 C': 'Shortcut C', '新建任务': 'New task', '搜索任务标题': 'Search titles', '按仓库筛选': 'Filter by repository',
  '收起侧栏': 'Collapse sidebar', '收起侧栏（⌘B）': 'Collapse sidebar (⌘B)', '展开侧栏': 'Expand sidebar', '展开侧栏（⌘B）': 'Expand sidebar (⌘B)',
  '全部仓库': 'All repos', '任务': 'Tasks', '有新结果，还没看': 'New result, not seen yet', '没有符合条件的任务': 'No matching tasks',
  '提交的任务会出现在这里': 'Your tasks show up here', '加载中…': 'Loading…', '加载更早的任务': 'Load older tasks', '已归档': 'Archived', '设置': 'Settings', '用量': 'Usage',

  // 用量
  '暂无用量记录': 'No usage yet',
  '执行': 'Attempt', '调用': 'Calls', '输入': 'Input', '读缓存': 'Cache read', '写缓存': 'Cache write', '输出': 'Output', '成本': 'Cost', '未定价': 'Unpriced',
  '估算成本合计 {c}': 'Estimated total {c}', '，不含未定价模型': ', excluding unpriced models',
  '时间范围': 'Time range', '近 {d} 天': 'Last {d} days', '估算成本': 'Estimated cost', 'LLM 调用': 'LLM calls', '输入 token': 'Input tokens', '输出 token': 'Output tokens',
  '有 {n} 次调用的模型没有配置单价，没有算进成本，实际花费会更高。': '{n} calls used models without a price. They are not in the cost, so the real spend is higher.',
  '该时间段暂无用量': 'No usage in this period',
  '日期': 'Date', '按 {tz} 的日期统计': 'Days in {tz}',

  // 时间 / 报错
  '刚刚': 'just now', '{n} 分钟前': '{n} min ago', '{n} 小时前': '{n} h ago', '{n} 天前': '{n} d ago',
  '连接不上服务器，请检查网络后重试': 'Cannot reach the server. Check your network and try again',
  '操作太频繁，请稍等一会儿再试': 'Too many requests. Wait a moment and try again',
  '找不到这项内容，可能已被删除，或者你没有权限查看': 'Not found. It may have been deleted, or you cannot see it',
  '暂时连不上仓库所在的网站，请稍后重试': 'Cannot reach the repository host right now. Try again later',
  '平台还没有配置密钥存储，请联系部署的人': 'Key storage is not configured. Contact whoever deployed Houston',
  '先在“设置 → 模型凭证”里添加一把 key，Agent 才能工作': 'Add a key under Settings → Model credentials first so the agent can work',
  '这把 key 已经被删除，请换一把': 'This key was deleted. Pick another one', '已经有一把同名的 key，换个名称': 'A key with this name exists. Choose another name',
  '这不像一个 API Key，请检查有没有复制完整': 'This does not look like an API key. Check that you copied all of it',
  '模型名里有不支持的字符': 'The model name has unsupported characters', '服务暂时不可用，请稍后重试': 'Service unavailable. Try again later',
  '找不到这个仓库，或者它不是公开仓库': 'Repository not found, or it is not public', '仓库里没有这个分支或标签': 'No such branch or tag in the repository',
  '新任务': 'New task', '已复制': 'Copied', '浏览器不允许自动复制，请手动选中后复制': 'The browser blocked copying. Select and copy it yourself',
  '返回': 'Back',

  // API Keys
  '正在使用它的脚本会立刻失效，而且无法恢复。': 'Scripts using it stop working at once. This cannot be undone.', '作废': 'Revoke', '已作废“{n}”': 'Revoked "{n}"',
  '通过': 'Authenticate via', '请求头鉴权。': 'header.',
  '名称': 'Name', '名称，例如 my-script': 'Name, e.g. my-script', '创建': 'Create', '已创建。现在就复制保存，离开页面后无法再次查看。': 'created. Copy it now: it will not be shown again.',
  '复制': 'Copy', '我已保存': 'I saved it', '还没有 API Key': 'No API keys yet', '前缀': 'Prefix', '创建时间': 'Created', '状态': 'Status', '{t} 作废': 'Revoked {t}', '有效': 'Active',

  // 归档
  '已取消归档': 'Unarchived', '已归档任务为只读，工作区会被回收，改动和日志保留。': 'Archived tasks are read-only; workspaces are reclaimed while changes and logs remain.',
  '没有归档的任务': 'No archived tasks',

  // 登录
  '用户名或密码不正确': 'Wrong username or password', '这个用户名已经有人用了，换一个试试': 'This username is taken. Try another', '创建账号': 'Create account', '登录': 'Sign in',
  '用户名': 'Username', '小写字母、数字、下划线或连字符': 'Lowercase letters, digits, underscore or hyphen', '至少 3 位，可用小写字母、数字、- 和 _': 'At least 3 characters: lowercase letters, digits, - and _',
  '密码': 'Password', '至少 8 位': 'At least 8 characters', '请稍候…': 'Please wait…', '创建并登录': 'Create and sign in', '已有账号？': 'Have an account?', '还没有账号？': 'No account yet?',
  '去登录': 'Sign in', '创建一个': 'Create one', '把编程任务交给 Agent，': 'Hand coding tasks to an agent,', '拿回代码和测试结果。': 'get back code and test results.',
  '斜纹那一段，执行任务的机器失联了。另一台从最近的检查点接着做完。': 'In the hatched stretch the machine running the task was lost. Another one finished it from the latest checkpoint.',

  // 模型
  '已保存“{n}”': 'Saved "{n}"', '平台会删掉这把 key。想再用的话，需要重新填写。': 'Houston deletes this key. To use it again you need to enter it again.', '已删除“{n}”': 'Deleted "{n}"',
  'Key 加密保存，仅由代理转发，不进入沙箱。': 'Keys are stored encrypted and forwarded only by the proxy, never entering the sandbox.', '添加 key': 'Add key',
  '例如：个人、公司': 'e.g. personal, work', '厂商': 'Provider', '厂商的 API Key': 'Provider API key', '末四位 {h}，不换就留空': 'Ends in {h}. Leave empty to keep it',
  '保存后不可再查看完整内容': 'Cannot be viewed in full after saving', '默认模型': 'Default model', '例如 {m}': 'e.g. {m}', '填写厂商文档里的模型名': 'Model name from the provider docs',
  '轻量模型（可选）': 'Light model (optional)', '用于检索等轻量步骤，留空则沿用默认模型': 'Used for lightweight steps; empty uses default model',
  '单任务 token 上限（万）': 'Token limit per task (10k)', '不限': 'No limit',
  '达到上限后中止任务，留空不限': 'Stops task at limit; empty for no limit',
  '保存': 'Save', '取消': 'Cancel', '上次修改': 'Last changed',

  // 新建页
  '要做什么？': 'What should we build?',
  '最近的任务': 'Recent tasks',

  // 设置
  '两次输入的新密码不一样': 'The new passwords do not match', '密码已修改。其他设备上的登录已失效': 'Password changed. Sessions on other devices are signed out',
  '当前密码不正确': 'Current password is wrong', '登出？': 'Sign out?', '没提交的草稿会丢掉。': 'Unsent drafts will be lost.', '登出': 'Sign out',
  '修改后其他设备的登录会失效': 'Signs out other devices', '修改密码': 'Change password', '当前密码': 'Current password',
  '新密码': 'New password', '再输一遍新密码': 'New password again',
  '界面': 'Interface', '语言': 'Language', '主题': 'Theme',
  '通知': 'Notifications', '任务完成或失败时通知我': 'Notify me when a task finishes or fails', '这个浏览器不支持通知': 'This browser does not support notifications',
  '浏览器已禁止通知，请在网站设置中开启': 'Notifications blocked in browser settings',
  '新建任务的默认值': 'Defaults for new tasks', '上次用的': 'Last used',
}
