<div align="center">

# Houston

**把编程任务交给 Agent，拿回代码补丁和测试结果。**

可以自己部署的编程 Agent 后台平台：在隔离的容器里执行，进度实时可见，worker 崩溃后从检查点继续。

[快速开始](#快速开始) · [功能](#功能) · [API](#api) · [架构](#架构) · [路线图](#路线图)

[English](README.md) | 简体中文

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/task-dark.png">
  <img src=".github/assets/task-light.png" width="100%" alt="Houston 的任务页面，显示与 Agent 的对话、代码改动和测试结果">
</picture>

</div>

## Houston 是什么

编程 Agent 完成一个任务可能要几分钟甚至更久。放在自己的终端里跑，关掉终端它就停了，它执行的命令也直接作用在你的机器上。

Houston 把这件事搬到后台。你提交一段需求，也可以附上一个 Git 仓库，然后就可以去做别的事。Agent 在一次性容器里写代码、跑测试，完成后你会拿到补丁和测试结果。

> [!NOTE]
> Houston 还在早期开发阶段，适合在本机试用，暂时不要部署到公网。详见[当前限制](#当前限制)。

## 功能

- **隔离执行**：每次执行使用一个新容器，非 root 用户、只读根文件系统，并限制 CPU、内存和进程数。
- **崩溃后继续**：Agent 每完成一步就保存检查点。worker 挂掉后，另一个 worker 从最近的检查点接着做。
- **实时进度**：在浏览器里看 Agent 的每一步，断线重连后不会漏掉消息，也可以随时取消。
- **直接看结果**：逐文件查看代码改动，用你指定的命令跑测试，一键下载补丁。
- **用量和成本**：按天、按模型、按任务统计 token 和估算成本。
- **全程追踪**：每个任务一条 OpenTelemetry 追踪，从提交请求一直到沙箱里的每次工具调用。
- **多用户**：任务和用量按用户隔离，支持 API Key 和请求限流。

<table>
<tr>
<td width="50%"><picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/recovery-dark.png">
  <img src=".github/assets/recovery-light.png" width="100%" alt="执行记录：第 1 次执行的 worker 失联，第 2 次从检查点恢复并成功">
</picture></td>
<td width="50%"><picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/changes-dark.png">
  <img src=".github/assets/changes-light.png" width="100%" alt="代码变更：逐文件显示新增的代码，测试通过 2/2">
</picture></td>
</tr>
<tr>
<td align="center">worker 被强杀后，从检查点 #2 继续</td>
<td align="center">代码改动和测试结果</td>
</tr>
</table>

## 快速开始

需要 Docker，以及 compose 和 buildx 插件。

```bash
deploy/up.sh
```

打开 <http://localhost:8080>，创建一个账号，写下需求就可以开始。

默认是**演示模式**，不需要 LLM key：一个固定脚本代替模型，不管输入什么，都只会写一个 `slugify` 函数。写文件、跑测试和保存检查点都是在沙箱里真实执行的。

想看崩溃恢复，运行下面的命令。它会在任务执行到一半时杀掉 worker：

```bash
deploy/demo.sh --crash
```

用完后关闭，数据会保留。加上 `--purge` 会把数据和自动生成的密钥一起删除：

```bash
deploy/down.sh
```

### 使用真实的 Agent

Houston 使用的编程 Agent 叫 Rove，源码在另一个仓库。用 `ROVE_SRC` 指定 Rove 的源码目录。启动后，每个用户在“模型”页添加自己的 LLM key，新建任务时选用：

```bash
ROVE_SRC=/path/to/rove deploy/up.sh --rove
```

> [!WARNING]
> 还没有用真实的 key 完整跑通过一次任务。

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

```bash
curl -N http://localhost:8080/api/tasks/$TASK_ID/events -H "X-API-Key: $HOUSTON_API_KEY"
```

第二条命令用返回的任务 ID 实时接收进度。如果客户端会自动重试，可以加上 `Idempotency-Key` 请求头，避免重复创建任务。任务完成后，从 `/api/tasks/$TASK_ID/artifacts/patch` 下载补丁。

## 架构

```mermaid
flowchart LR
    B[浏览器或脚本] --> N[nginx]
    N --> A[API<br/>FastAPI]
    A --> P[(PostgreSQL<br/>任务、事件、检查点)]
    A <--> R[(Redis<br/>唤醒通知、限流)]
    W[Worker x2] --> P
    W --> R
    W -- docker.sock --> S[沙箱<br/>每次执行一个容器]
    A -. 追踪 .-> J[Jaeger]
    W -. 追踪 .-> J
```

PostgreSQL 既是任务队列，也是唯一的数据来源。Redis 只存丢了也没关系的数据：它挂掉时，事件流退回轮询，限流则直接放行。

### 可靠性设计

| 问题 | 做法 | 代码 |
|---|---|---|
| 两个 worker 抢同一个任务 | `SELECT … FOR UPDATE SKIP LOCKED`，认领结果写在同一个事务里 | [`claiming.py`](backend/app/services/claiming.py) |
| worker 执行到一半崩溃 | worker 定期续租，租约 30 秒。过期后任务放回队列，执行满 3 次仍未完成就标记为 `dead` | [`heartbeat.py`](backend/app/worker/heartbeat.py) |
| 丢了任务的慢 worker 又回来写结果 | 每次认领 `attempt` 加一，只有 `attempt` 仍然一致，才能写入任务结果和事件（fencing） | [`terminal.py`](backend/app/worker/terminal.py) |
| 长任务需要重新执行 | Agent 每完成一步就保存检查点，下一次从最近的检查点继续 | [`checkpoints.py`](backend/app/services/checkpoints.py) |
| 浏览器断线 | 事件先入库再通知，重连后从上次的事件 ID 接着读 | [`events.py`](backend/app/api/events.py) |
| Agent 运行不可信的代码 | 容器以非 root 用户运行，根文件系统只读，去掉全部 capabilities，并限制 CPU、内存和进程数 | [`sandbox.py`](backend/app/worker/sandbox.py) |
| Agent 想把代码或 key 传出去 | 沙箱拿到的是假 key，每个任务一个独立网络，只连得到 LLM 代理；代理换上真 key，只转发白名单里的请求字段 | [`sandbox.py`](backend/app/worker/sandbox.py)、[`proxy/`](backend/app/proxy) |
| 用户猜到别人的任务 ID | 归属条件写在查询里，别人的任务和不存在的任务返回同样的 404 | [`tasks.py`](backend/app/api/tasks.py) |

## 当前限制

- 沙箱只能通过 LLM 代理访问模型，所以 Agent 不能联网查资料、安装依赖，测试命令也在断网环境下运行。
- 重新创建代理容器（比如改了配置后重新启动）会断开正在运行的任务的模型连接。
- worker 能访问 `docker.sock`，约等于拥有宿主机的 root 权限。
- 没有 HTTPS，所以默认只监听 `127.0.0.1`。
- worker 被杀后，它的沙箱可能还会继续写几秒文件，所以恢复时文件可能比检查点更新。
- 登出只清除浏览器里的 Cookie，已经被复制走的 JWT 在过期前仍然有效（默认 24 小时）。
- 目前只在 macOS + Colima 上测试过，还没有在 Linux 上测试。

## 路线图

- [x] LLM 代理：真 key 不进沙箱，并限制每个任务的 token 用量
- [x] 沙箱网络：只能访问 LLM 代理
- [ ] 多轮对话：任务完成后继续提要求
- [ ] 部署到 Kubernetes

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
