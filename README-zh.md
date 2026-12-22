<div align="center">

# Houston

**把编程任务交给 Agent，拿回代码补丁和测试结果。**

可以自己部署的编程 Agent 后台平台：在隔离的容器里执行，进度实时可见，worker 崩溃后从检查点继续。

[真实运行](#真实运行从零写一个关系型数据库) · [功能](#功能) · [快速开始](#快速开始) · [API](#api) · [架构](#架构)

[English](README.md) | 简体中文

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/task-dark.png">
  <img src=".github/assets/task-light.png" width="100%" alt="真实任务的页面：Agent 从零写了一个关系型数据库，用时 14 分 8 秒，改了 17 个文件">
</picture>

一次真实运行：Agent 用 14 分钟从零写出一个关系型数据库

</div>

## Houston 是什么

编程 Agent 完成一个任务可能要几分钟甚至更久。放在自己的终端里跑，关掉终端它就停了，它执行的命令也直接作用在你的机器上。

Houston 把这件事搬到后台。你提交一段需求，也可以附上一个 Git 仓库，然后就可以去做别的事。Agent 在一次性容器里写代码、跑测试，完成后你会拿到补丁和测试结果。

> [!NOTE]
> Houston 还在早期开发阶段，适合在本机试用，暂时不要部署到公网。详见[当前限制](#当前限制)。

## 真实运行：从零写一个关系型数据库

交给 Agent 的需求是：只用 Python 标准库写一个小型关系型数据库，包括分页存储、B+Tree、WAL 崩溃恢复、MVCC 事务和 SQL 执行器，并写好测试。

| Agent 和模型 | 用时 | 模型调用 | 检查点 | 代码改动 | 估算成本 |
|---|---|---|---|---|---|
| Pi，`deepseek-flash` | 14 分 8 秒 | 59 次 | 59 个 | 17 个文件，+5963 行 | $0.23 |

下面节选自这个任务的事件记录，时间从 worker 开始执行算起，省略了大部分步骤：

```text
 0:07  run_started   agent=pi  model=deepseek-flash
 2:34  write         minisql/errors.py，之后依次写 WAL、存储、B+Tree、SQL 解析和执行器
10:22  write         tests/test_storage.py，之后再写 5 个测试文件
11:29  pytest -q     7 failed, 31 passed, 1 error
12:10  pytest -q     22 failed, 14 errors：OSError: [Errno 28] No space left on device
12:12  df -h         tmpfs  64M  64M  0  100%  /tmp
12:18  rm -rf        清理 /tmp/pytest-of-agent
12:21  python3       修改 minisql/wal.py，用 zlib 压缩 WAL 里的页镜像
13:04  pytest -q     38 passed in 10.85s，/tmp 只用了 14M
14:07  run_finished  completed，共 59 个检查点
14:08  artifacts     patch 220161 字节
```

沙箱的 `/tmp` 上限是 64 MB，测试产生的 WAL 把它写满了。Agent 用 `df` 查出原因，压缩了 WAL，并在一个测试里加了定期 checkpoint，之后测试才全部通过。它也改了几处自己写错的测试断言，所以“38 个通过”只能说明代码符合 Agent 自己的测试。

<table>
<tr>
<td width="50%"><picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/record-dark.png">
  <img src=".github/assets/record-light.png" width="100%" alt="运行记录：测试失败后，Agent 用 df 发现 /tmp 已经写满">
</picture></td>
<td width="50%"><picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/changes-dark.png">
  <img src=".github/assets/changes-light.png" width="100%" alt="代码改动：Agent 在 wal.py 里用 zlib 压缩页镜像">
</picture></td>
</tr>
<tr>
<td align="center">测试失败后，Agent 查出 <code>/tmp</code> 已写满</td>
<td align="center">它在 <code>wal.py</code> 里加上了压缩</td>
</tr>
</table>

<details>
<summary>其他几次真实运行</summary>

| 任务 | Agent | 结果 | 用时 | 模型调用 | 成本 |
|---|---|---|---|---|---|
| 从零写一个 LSM-Tree KV 存储 | Pi | 成功 | 2 分 43 秒 | 12 次 | $0.06 |
| 从零写一个小型关系型数据库 | Pi | 失败：一次回复达到 32K 的输出上限 | 2 分 54 秒 | 5 次 | $0.04 |
| 一段 15 轮的对话 | Rove | 每一轮都成功 | – | 41 次 | $0.05 |

上面展示的数据库任务，是把输出上限调到 128K 之后的重跑。

</details>

这些任务于 2026 年 12 月在一台 4 核的 Ubuntu 24.04 虚拟机上运行，成本按公开价格估算。这只是几次运行，不是基准测试；任务都没有填测试命令，所以 Houston 没有独立检查代码。

## 功能

- **隔离执行**：每次执行使用一个新容器，非 root 用户、只读根文件系统，并限制 CPU、内存和进程数。
- **真 key 不进沙箱**：每个用户用自己的 LLM key，Agent 只拿到一把临时的假 key，这次执行结束就失效。
- **崩溃后继续**：Agent 每完成一步就保存检查点。worker 挂掉后，另一个 worker 从最近的检查点接着做。
- **继续追问**：任务完成后可以接着提要求，Agent 会沿用之前的对话和文件。
- **实时进度**：在浏览器里看 Agent 的每一步，断线重连后不会漏掉消息，也可以随时取消。
- **直接看结果**：逐文件查看代码改动，用你指定的命令跑测试，一键下载补丁。
- **可以换 Agent**：支持 [Pi](#使用真实的-agent) 和 Rove，隔离、恢复和计量对两者都一样。
- **用量和成本**：按天、按模型、按任务统计 token 和估算成本，也可以给每个任务设 token 上限。
- **全程追踪**：每个任务一条 OpenTelemetry 追踪，从提交请求一直到沙箱里的每次工具调用。
- **多用户**：任务和用量按用户隔离，支持 API Key 和请求限流。

## 快速开始

需要 Docker，以及 compose 和 buildx 插件。

```bash
git clone https://github.com/Cocoyzh/houston.git
cd houston
deploy/up.sh
```

打开 <http://localhost:8080>，创建一个账号，写下需求就可以开始。

默认是**演示模式**，不需要 LLM key：一个固定脚本代替模型，不管输入什么，都只会写一个 `slugify` 函数。写文件、跑测试和保存检查点都是在沙箱里真实执行的。

想看崩溃恢复，运行下面的命令。它会在任务执行到一半时杀掉 worker：

```bash
deploy/demo.sh --crash
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/recovery-dark.png">
  <img src=".github/assets/recovery-light.png" width="100%" alt="演示任务的运行记录：第 1 次执行的 worker 失联，第 2 次从检查点恢复并成功">
</picture>

用完后关闭，数据会保留。加上 `--purge` 会把数据和自动生成的密钥一起删除：

```bash
deploy/down.sh
```

### 使用真实的 Agent

Houston 支持两种编程 Agent：[Pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent) 是开源的，已经装在沙箱镜像里；[Rove](https://github.com/Cocoyzh/Rove) 是我自己写的，源码在另一个仓库。即使只用 Pi，构建镜像也需要 Rove 的源码，所以先把它克隆下来，再用 `ROVE_SRC` 指定目录（要用绝对路径，本机还需要有 `rsync`）：

```bash
git clone https://github.com/Cocoyzh/Rove.git ~/Rove
ROVE_SRC=~/Rove deploy/up.sh --rove
```

启动后，每个用户在“设置 → 模型凭证”里添加自己的 LLM key，新建任务时选用。目前支持 Anthropic、DeepSeek 和 MiniMax。新任务默认使用 Pi，也可以改选 Rove。

## API

提交任务、查看进度和取消，都可以用脚本完成。在网页的 **API Keys** 页面创建一个 Key，然后提交任务：

```bash
curl http://localhost:8080/api/tasks \
  -H "X-API-Key: $HOUSTON_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "title": "实现 slugify",
    "prompt": "写一个 slugify 函数，并写测试",
    "executor_type": "rove",
    "test_command": "python -m unittest -v"
  }'
```

演示模式下可以直接运行。使用真实的 Agent 时，把 `executor_type` 设为 `pi` 或 `rove`，并加上 `llm_key_id`，也就是你保存的某把 LLM key 的 ID。`GET /api/llm/keys` 可以列出它们，但只认登录状态，不认 API Key。

```bash
curl -N http://localhost:8080/api/tasks/$TASK_ID/events -H "X-API-Key: $HOUSTON_API_KEY"
```

这条命令用返回的任务 ID 实时接收进度。如果客户端会自动重试，可以加上 `Idempotency-Key` 请求头，避免重复创建任务。任务完成后，从 `/api/tasks/$TASK_ID/artifacts/patch` 下载补丁；也可以向 `/api/tasks/$TASK_ID/turns` 提交新的 `prompt` 继续追问。

## 架构

```mermaid
flowchart LR
    B[浏览器或脚本] --> N[nginx]
    N --> A[API<br/>FastAPI]
    A --> P[(PostgreSQL<br/>任务、事件、检查点、用量)]
    A <--> R[(Redis<br/>唤醒通知、限流)]
    W[Worker x2] --> P
    W --> R
    W -- docker.sock --> S[沙箱<br/>每次执行一个容器]
    S -- 假 key --> X[LLM 代理]
    X -- 真 key --> L[模型厂商]
    X --> P
    A -. 追踪 .-> J[Jaeger]
    W -. 追踪 .-> J
```

PostgreSQL 既是任务队列，也是唯一的数据来源。Redis 只存丢了也没关系的数据：它挂掉时，事件流退回轮询，限流则直接放行。

### 可靠性设计

| 问题 | 做法 | 代码 |
|---|---|---|
| 两个 worker 抢同一个任务 | `SELECT … FOR UPDATE SKIP LOCKED`，认领结果写在同一个事务里 | [`claiming.py`](backend/app/services/claiming.py) |
| worker 执行到一半崩溃 | worker 定期续租，租约 30 秒。过期后任务放回队列，同一轮执行满 3 次仍未完成就标记为 `dead` | [`heartbeat.py`](backend/app/worker/heartbeat.py) |
| 丢了任务的慢 worker 又回来写结果 | 每次认领 `attempt` 加一，只有 `attempt` 仍然一致，才能写入任务结果和事件（fencing） | [`terminal.py`](backend/app/worker/terminal.py) |
| 长任务需要重新执行 | Agent 每完成一步就保存检查点，下一次从最近的检查点继续 | [`checkpoints.py`](backend/app/services/checkpoints.py) |
| 追问之后，上一轮的 worker 又回来写结果 | `attempt` 跨轮只增不减，旧 worker 仍然过不了同一个检查 | [`tasks.py`](backend/app/api/tasks.py) |
| 浏览器断线 | 事件先入库再通知，重连后从上次的事件 ID 接着读 | [`events.py`](backend/app/api/events.py) |
| Agent 运行不可信的代码 | 容器以非 root 用户运行，根文件系统只读，去掉全部 capabilities，并限制 CPU、内存和进程数 | [`sandbox.py`](backend/app/worker/sandbox.py) |
| Agent 想把代码或 key 传出去 | 沙箱拿到的是假 key，每次执行一个独立网络，只连得到 LLM 代理；代理换上真 key，只转发白名单里的请求字段 | [`sandbox.py`](backend/app/worker/sandbox.py)、[`proxy/`](backend/app/proxy) |
| 用户猜到别人的任务 ID | 归属条件写在查询里，别人的任务和不存在的任务返回同样的 404 | [`tasks.py`](backend/app/api/tasks.py) |

## 当前限制

- 沙箱只能通过 LLM 代理访问模型，所以 Agent 不能联网查资料、安装依赖，测试命令也在断网环境下运行。镜像里自带 Python、Node.js、Git、ripgrep 和 pytest。
- token 上限在每次调用前检查，所以可能超出正在进行的那几次调用。Pi 没有步数限制，只靠这个上限和任务超时来停止。
- LLM 代理只能运行一个实例。
- 重新创建代理容器（比如改了配置后重新启动）会断开正在运行的任务的模型连接。
- worker 能访问 `docker.sock`，约等于拥有宿主机的 root 权限。
- 没有 HTTPS，所以默认只监听 `127.0.0.1`。
- worker 被杀后，它的沙箱可能还会继续写几秒文件，所以恢复时文件可能比检查点更新。
- 登出只清除浏览器里的 Cookie，已经被复制走的 JWT 在过期（默认 24 小时）或用户修改密码之前仍然有效。
- Linux 上的测试还不完整：在 Ubuntu 24.04 上跑过真实任务，但测试套件和崩溃演示只在 macOS + Colima 上运行过。

## 参与开发

需要 [uv](https://docs.astral.sh/uv/)、Node.js 和 Docker。

<details>
<summary>搭建本地开发环境</summary>

启动 PostgreSQL、Redis 和 Jaeger：

```bash
docker compose up -d --wait
```

把 `backend/.env.example` 复制为 `backend/.env`，并填写 `JWT_SECRET`，文件里写了生成方法。然后在 `backend/` 目录下建表：

```bash
uv run alembic upgrade head
```

启动 API，再打开另一个终端启动 worker：

```bash
uv run uvicorn app.main:app --reload
```

```bash
uv run python -m app.worker.main
```

测试使用单独的数据库。先创建一次，再运行测试：

```bash
docker compose exec postgres createdb -U agentrunner agentrunner_test
```

```bash
uv run pytest
```

前端在 `frontend/` 目录下运行 `npm install` 和 `npm run dev`。

</details>

```text
backend/    FastAPI 服务、worker、数据库迁移和测试
frontend/   Vue 网页和 nginx 配置
deploy/     全栈 compose 文件、启动和关闭脚本、演示脚本
docker/     沙箱镜像和演示用的脚本 Agent
```
