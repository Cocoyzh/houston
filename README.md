<div align="center">

# Houston

**Hand a coding task to an agent. Get back a patch and test results.**

A self-hosted platform for running coding agents in the background: isolated containers, live progress, and tasks that resume from a checkpoint when a worker crashes.

[Real run](#a-real-run-a-relational-database-from-scratch) · [Features](#features) · [Quick start](#quick-start) · [API](#api) · [Architecture](#architecture)

English | [简体中文](README-zh.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/task-dark.png">
  <img src=".github/assets/task-light.png" width="100%" alt="A real task: the agent wrote a relational database from scratch in 14 minutes 8 seconds, changing 17 files">
</picture>

A real run: the agent wrote a relational database from scratch in 14 minutes

</div>

## What is Houston?

A coding agent can take minutes or longer to finish a task. Run it in your own terminal and it stops when you close the window, and every command it runs acts directly on your machine.

Houston moves that work to the background. Submit a prompt and, optionally, a Git repository, then go and do something else. The agent writes code and runs tests in a throwaway container, and you get back a patch with the test results.

> [!NOTE]
> Houston is at an early stage. Try it on your own machine, but do not expose it to the internet yet. See [Current limitations](#current-limitations).

## A real run: a relational database from scratch

The task was to write a small relational database using only the Python standard library, with paged storage, a B+tree, WAL crash recovery, MVCC transactions, a SQL executor and tests.

| Agent and model | Time | Model calls | Checkpoints | Changes | Estimated cost |
|---|---|---|---|---|---|
| Pi, `deepseek-flash` | 14 min 8 s | 59 | 59 | 17 files, +5963 lines | $0.23 |

This excerpt comes from the task's event log. Times count from when the worker started, and most steps are left out:

```text
 0:07  run_started   agent=pi  model=deepseek-flash
 2:34  write         minisql/errors.py, then the WAL, storage, B+tree, SQL parser and executor
10:22  write         tests/test_storage.py, then five more test files
11:29  pytest -q     7 failed, 31 passed, 1 error
12:10  pytest -q     22 failed, 14 errors: OSError: [Errno 28] No space left on device
12:12  df -h         tmpfs  64M  64M  0  100%  /tmp
12:18  rm -rf        clears /tmp/pytest-of-agent
12:21  python3       edits minisql/wal.py to compress WAL page images with zlib
13:04  pytest -q     38 passed in 10.85s, with /tmp down to 14M
14:07  run_finished  completed, 59 checkpoints
14:08  artifacts     patch of 220161 bytes
```

The sandbox limits `/tmp` to 64 MB, and the WAL files written by the tests filled it. The agent found the cause with `df`, compressed the WAL and added periodic checkpoints to one test before everything passed. It also corrected some of its own test assertions, so "38 passed" only shows that the code meets the agent's own tests.

<table>
<tr>
<td width="50%"><picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/record-dark.png">
  <img src=".github/assets/record-light.png" width="100%" alt="Run history: after a test failure, the agent used df and found /tmp full">
</picture></td>
<td width="50%"><picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/changes-dark.png">
  <img src=".github/assets/changes-light.png" width="100%" alt="Code changes: the agent compresses page images with zlib in wal.py">
</picture></td>
</tr>
<tr>
<td align="center">After the tests fail, the agent finds <code>/tmp</code> full</td>
<td align="center">It adds compression in <code>wal.py</code></td>
</tr>
</table>

<details>
<summary>Other real runs</summary>

| Task | Agent | Result | Time | Model calls | Cost |
|---|---|---|---|---|---|
| Write an LSM-tree key-value store from scratch | Pi | Succeeded | 2 min 43 s | 12 | $0.06 |
| Write a small relational database from scratch | Pi | Failed: one reply hit the 32K output limit | 2 min 54 s | 5 | $0.04 |
| A 15-turn conversation | Rove | Every turn succeeded | – | 41 | $0.05 |

The database run shown above is the retry after raising the output limit to 128K.

</details>

These tasks ran on a 4-core Ubuntu 24.04 VM in December 2026, and costs are estimates based on list prices. This is a handful of runs, not a benchmark. None of them had a test command, so Houston did not check the code independently.

## Features

- **Isolated runs**: every attempt gets a new container with a non-root user, a read-only root filesystem, and CPU, memory and process limits.
- **Keys stay out of the sandbox**: each user brings their own LLM key. The agent only gets a temporary stand-in that stops working when the attempt ends.
- **Crash recovery**: the agent saves a checkpoint after each step. If a worker dies, another one continues from the latest checkpoint.
- **Follow-ups**: when a task finishes, keep talking to the agent. It continues with the same conversation and files.
- **Live progress**: watch each step in the browser, reconnect without missing messages, and cancel at any time.
- **Reviewable results**: read the changes file by file, run tests with your own command, and download the patch.
- **Choice of agent**: run [Pi](#use-a-real-agent) or Rove. Isolation, recovery and metering work the same for both.
- **Usage and cost**: token counts and estimated cost by day, model and task, plus an optional token cap per task.
- **End-to-end tracing**: one OpenTelemetry trace per task, from the submit request to each tool call in the sandbox.
- **Multi-user**: tasks and usage are private to each user, with API keys and rate limits.

The web UI is in Chinese by default. To switch to English, open Settings (设置) after signing in and change the language (语言).

## Quick start

You need Docker with the compose and buildx plugins.

```bash
git clone https://github.com/Cocoyzh/houston.git
cd houston
deploy/up.sh
```

Open <http://localhost:8080>, create an account (创建一个), describe a task, and press the arrow button to start it.

This starts **demo mode**, which needs no LLM key. A fixed script stands in for the model, so it writes the same `slugify` function whatever you ask for. The file edits, test runs and checkpoints really happen in the sandbox.

To see crash recovery, run this command. It kills a worker in the middle of a task:

```bash
deploy/demo.sh --crash
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/recovery-dark.png">
  <img src=".github/assets/recovery-light.png" width="100%" alt="Run history of the demo task: the first worker was lost, and the second attempt resumed from a checkpoint and succeeded">
</picture>

Shut everything down when you are done. Your data is kept; add `--purge` to delete it along with the generated secrets:

```bash
deploy/down.sh
```

### Use a real agent

Houston can run two coding agents: [Pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent), an open-source agent that is installed in the sandbox image, and [Rove](https://github.com/Cocoyzh/Rove), my own agent, which lives in a separate repository. Building the image needs the Rove source even if you only use Pi, so clone it first and point `ROVE_SRC` at it (use an absolute path; `rsync` must also be installed):

```bash
git clone https://github.com/Cocoyzh/Rove.git ~/Rove
ROVE_SRC=~/Rove deploy/up.sh --rove
```

Each user then adds an LLM key under **Settings → Model credentials** (设置 → 模型凭证) and picks it when starting a task. Anthropic, DeepSeek and MiniMax are supported. New tasks use Pi unless you choose Rove.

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

This works as is in demo mode. With a real agent, set `executor_type` to `pi` or `rove` and add `llm_key_id`, the ID of one of your saved LLM keys. `GET /api/llm/keys` lists them, but only for a signed-in session, not for an API key.

```bash
curl -N http://localhost:8080/api/tasks/$TASK_ID/events -H "X-API-Key: $HOUSTON_API_KEY"
```

This command uses the returned task ID to stream progress. If your client retries automatically, send an `Idempotency-Key` header to avoid creating duplicate tasks. When the task finishes, download the patch from `/api/tasks/$TASK_ID/artifacts/patch`, or follow up by posting a new `prompt` to `/api/tasks/$TASK_ID/turns`.

## Architecture

```mermaid
flowchart LR
    B[Browser or script] --> N[nginx]
    N --> A[API<br/>FastAPI]
    A --> P[(PostgreSQL<br/>tasks, events, checkpoints, usage)]
    A <--> R[(Redis<br/>wake-ups, rate limits)]
    W[Workers x2] --> P
    W --> R
    W -- docker.sock --> S[Sandbox<br/>one container per attempt]
    S -- temporary key --> X[LLM proxy]
    X -- real key --> L[LLM provider]
    X --> P
    A -. traces .-> J[Jaeger]
    W -. traces .-> J
```

PostgreSQL is both the task queue and the source of truth. Redis holds only data that is safe to lose: if it goes down, event streams fall back to polling and rate limits let requests through.

### Reliability

| Problem | Approach | Code |
|---|---|---|
| Two workers claim the same task | `SELECT … FOR UPDATE SKIP LOCKED`, with the claim written in the same transaction | [`claiming.py`](backend/app/services/claiming.py) |
| A worker dies mid-task | Workers renew a 30-second lease. When it expires, a reaper requeues the task; after 3 attempts in one turn it is marked `dead` | [`heartbeat.py`](backend/app/worker/heartbeat.py) |
| A slow worker returns after losing its task | Each claim increments `attempt`, and task results and events are written only if the attempt still matches (fencing) | [`terminal.py`](backend/app/worker/terminal.py) |
| A long task has to restart | The agent saves a checkpoint after each step, and the next attempt resumes from the latest one | [`checkpoints.py`](backend/app/services/checkpoints.py) |
| A worker from an earlier turn returns after a follow-up | `attempt` keeps counting up across turns, so its writes still fail the same check | [`tasks.py`](backend/app/api/tasks.py) |
| The browser disconnects | Events are stored before they are announced, so a reconnecting client continues from its last event ID | [`events.py`](backend/app/api/events.py) |
| The agent runs untrusted code | Non-root container, read-only root filesystem, no capabilities, and CPU, memory and process limits | [`sandbox.py`](backend/app/worker/sandbox.py) |
| The agent tries to send out code or keys | The sandbox holds a fake key and sits on its own network that reaches only the LLM proxy; the proxy swaps in the real key and forwards only allowed request fields | [`sandbox.py`](backend/app/worker/sandbox.py), [`proxy/`](backend/app/proxy) |
| A user guesses another user's task ID | Ownership is part of the query, and someone else's task returns the same 404 as a missing one | [`tasks.py`](backend/app/api/tasks.py) |

## Current limitations

- The sandbox reaches only the LLM proxy, so the agent cannot browse or install packages, and test commands run offline. The image includes Python, Node.js, Git, ripgrep and pytest.
- The token cap is checked before each call, so a task can go over it by the calls already in progress. Pi has no step limit; only this cap and the task timeout stop it.
- The LLM proxy runs as a single instance.
- Recreating the proxy container (for example after changing its config) cuts off model calls for running tasks.
- Workers have access to `docker.sock`, which is roughly equivalent to root on the host.
- There is no HTTPS, so Houston listens on `127.0.0.1` by default.
- After a worker is killed, its sandbox can keep writing for a few seconds, so a resumed task may see files newer than its checkpoint.
- Logging out clears the browser cookie, but a copied JWT stays valid until it expires (24 hours by default) or the user changes their password.
- Testing on Linux is partial. Houston has run real tasks on Ubuntu 24.04, but the test suite and the crash demo have only been run on macOS with Colima.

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
