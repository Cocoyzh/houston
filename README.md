<div align="center">

# Houston

**Hand a coding task to an agent. Get back a patch and test results.**

A self-hosted platform for running coding agents in the background: isolated containers, live progress, and tasks that resume from a checkpoint when a worker crashes.

[Quick start](#quick-start) · [Features](#features) · [API](#api) · [Architecture](#architecture) · [Roadmap](#roadmap)

English | [简体中文](README-zh.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/task-dark.png">
  <img src=".github/assets/task-light.png" width="100%" alt="A Houston task page showing the conversation with the agent, code changes and test results">
</picture>

</div>

## What is Houston?

A coding agent can take minutes or longer to finish a task. Run it in your own terminal and it stops when you close the window, and every command it runs acts directly on your machine.

Houston moves that work to the background. Submit a prompt and, optionally, a Git repository, then go and do something else. The agent writes code and runs tests in a throwaway container, and you get back a patch with the test results.

> [!NOTE]
> Houston is at an early stage. Try it on your own machine, but do not expose it to the internet yet. See [Current limitations](#current-limitations).

## Features

- **Isolated runs**: every attempt gets a new container with a non-root user, a read-only root filesystem, and CPU, memory and process limits.
- **Crash recovery**: the agent saves a checkpoint after each step. If a worker dies, another one continues from the latest checkpoint.
- **Live progress**: watch each step in the browser, reconnect without missing messages, and cancel at any time.
- **Reviewable results**: read the changes file by file, run tests with your own command, and download the patch.
- **Usage and cost**: token counts and estimated cost by day, model and task.
- **End-to-end tracing**: one OpenTelemetry trace per task, from the submit request to each tool call in the sandbox.
- **Multi-user**: tasks and usage are private to each user, with API keys and rate limits.

<table>
<tr>
<td width="50%"><picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/recovery-dark.png">
  <img src=".github/assets/recovery-light.png" width="100%" alt="Run history: the first worker was lost, and the second attempt resumed from a checkpoint and succeeded">
</picture></td>
<td width="50%"><picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/changes-dark.png">
  <img src=".github/assets/changes-light.png" width="100%" alt="Code changes shown file by file, with 2 of 2 tests passing">
</picture></td>
</tr>
<tr>
<td align="center">Resuming from checkpoint #2 after a worker was killed</td>
<td align="center">Code changes and test results</td>
</tr>
</table>

The web UI is currently in Chinese only.

## Quick start

You need Docker with the compose and buildx plugins.

```bash
deploy/up.sh
```

Open <http://localhost:8080>, create an account (创建一个), describe a task, and start it (开始执行).

This starts **demo mode**, which needs no LLM key. A fixed script stands in for the model, so it writes the same `slugify` function whatever you ask for. The file edits, test runs and checkpoints really happen in the sandbox.

To see crash recovery, run this command. It kills a worker in the middle of a task:

```bash
deploy/demo.sh --crash
```

Shut everything down when you are done. Your data is kept; add `--purge` to delete it along with the generated secrets:

```bash
deploy/down.sh
```

### Use a real agent

Houston runs a coding agent called Rove, which lives in a separate repository. Point `ROVE_SRC` at the Rove source directory. Each user then adds their own LLM key on the **Models** page (模型) and picks one when starting a task:

```bash
ROVE_SRC=/path/to/rove deploy/up.sh --rove
```

> [!WARNING]
> A full task has not been run with a real key yet.

## API

Scripts can submit, follow and cancel tasks too. Create a key on the **API Keys** page, then submit a task:

```bash
curl http://localhost:8080/api/tasks \
  -H "X-API-Key: $HOUSTON_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "title": "Implement slugify",
    "prompt": "Write a slugify function with tests",
    "executor_type": "rove",
    "test_command": "python -m unittest -v"
  }'
```

```bash
curl -N http://localhost:8080/api/tasks/$TASK_ID/events -H "X-API-Key: $HOUSTON_API_KEY"
```

The second command uses the returned task ID to stream progress. If your client retries automatically, send an `Idempotency-Key` header to avoid creating duplicate tasks. When the task finishes, download the patch from `/api/tasks/$TASK_ID/artifacts/patch`.

## Architecture

```mermaid
flowchart LR
    B[Browser or script] --> N[nginx]
    N --> A[API<br/>FastAPI]
    A --> P[(PostgreSQL<br/>tasks, events, checkpoints)]
    A <--> R[(Redis<br/>wake-ups, rate limits)]
    W[Workers x2] --> P
    W --> R
    W -- docker.sock --> S[Sandbox<br/>one container per attempt]
    A -. traces .-> J[Jaeger]
    W -. traces .-> J
```

PostgreSQL is both the task queue and the source of truth. Redis holds only data that is safe to lose: if it goes down, event streams fall back to polling and rate limits let requests through.

### Reliability

| Problem | Approach | Code |
|---|---|---|
| Two workers claim the same task | `SELECT … FOR UPDATE SKIP LOCKED`, with the claim written in the same transaction | [`claiming.py`](backend/app/services/claiming.py) |
| A worker dies mid-task | Workers renew a 30-second lease. When it expires, a reaper requeues the task; after 3 attempts it is marked `dead` | [`heartbeat.py`](backend/app/worker/heartbeat.py) |
| A slow worker returns after losing its task | Each claim increments `attempt`, and task results and events are written only if the attempt still matches (fencing) | [`terminal.py`](backend/app/worker/terminal.py) |
| A long task has to restart | The agent saves a checkpoint after each step, and the next attempt resumes from the latest one | [`checkpoints.py`](backend/app/services/checkpoints.py) |
| The browser disconnects | Events are stored before they are announced, so a reconnecting client continues from its last event ID | [`events.py`](backend/app/api/events.py) |
| The agent runs untrusted code | Non-root container, read-only root filesystem, no capabilities, and CPU, memory and process limits | [`sandbox.py`](backend/app/worker/sandbox.py) |
| The agent tries to send out code or keys | The sandbox holds a fake key and sits on its own network that reaches only the LLM proxy; the proxy swaps in the real key and forwards only allowed request fields | [`sandbox.py`](backend/app/worker/sandbox.py), [`proxy/`](backend/app/proxy) |
| A user guesses another user's task ID | Ownership is part of the query, and someone else's task returns the same 404 as a missing one | [`tasks.py`](backend/app/api/tasks.py) |

## Current limitations

- The sandbox reaches only the LLM proxy, so the agent cannot browse or install packages, and test commands run offline.
- Recreating the proxy container (for example after changing its config) cuts off model calls for running tasks.
- Workers have access to `docker.sock`, which is roughly equivalent to root on the host.
- There is no HTTPS, so Houston listens on `127.0.0.1` by default.
- After a worker is killed, its sandbox can keep writing for a few seconds, so a resumed task may see files newer than its checkpoint.
- Logging out clears the browser cookie, but a copied JWT stays valid until it expires (24 hours by default).
- Houston has only been tested on macOS with Colima, not on Linux.

## Roadmap

- [x] LLM proxy that holds each user's key and enforces a per-task token limit
- [x] Sandbox network that can reach only the LLM proxy
- [ ] Multi-turn conversations: follow up after a task finishes
- [ ] Kubernetes deployment

## Development

You need [uv](https://docs.astral.sh/uv/), Node.js and Docker.

<details>
<summary>Set up a local development environment</summary>

Start PostgreSQL, Redis and Jaeger:

```bash
docker compose up -d --wait
```

Copy `backend/.env.example` to `backend/.env` and set `JWT_SECRET`; the file shows how to generate one. Then, from `backend/`, create the tables:

```bash
uv run alembic upgrade head
```

Start the API, and in another terminal the worker:

```bash
uv run uvicorn app.main:app --reload
```

```bash
uv run python -m app.worker.main
```

The tests use their own database. Create it once, then run them:

```bash
docker compose exec postgres createdb -U agentrunner agentrunner_test
```

```bash
uv run pytest
```

For the frontend, run `npm install` and `npm run dev` in `frontend/`.

</details>

```text
backend/    FastAPI service, worker, migrations and tests
frontend/   Vue web UI and the nginx configuration
deploy/     Full-stack compose file, start/stop scripts and the demo
docker/     Sandbox image and the scripted demo agent
```
