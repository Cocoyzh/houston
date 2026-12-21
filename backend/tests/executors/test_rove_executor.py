"""S2D2 RoveExecutor 验收测试：全部用 fake_rove.py，不调真 LLM。

约定的接口（测试依赖它，实现由你写）：
    RoveExecutor(command: list[str], workspace_root: Path, kill_grace: float = 5.0)
    - command：启动 Rove 的 argv（测试里换成假 Rove）
    - 工作区：workspace_root / str(task_id) / str(attempt)，由 executor 创建，作为子进程 cwd
    - kill_grace：SIGTERM 之后等多久再 SIGKILL
    - Rove 的事件以原 type 作为 event_type 调 ctx.emit（未知 type 不得原样落库）
"""
import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path

import pytest

from app.worker.executors.base import ExecutionContext
from app.worker.executors.rove import RoveExecutor

FAKE_ROVE = Path(__file__).with_name("fake_rove.py")
SECRET = "sk-test-SECRET-123456"
TIMEOUT = 10  # 超过它基本就是死锁


class Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict | None]] = []

    async def __call__(self, event_type: str, message: str, payload: dict | None = None) -> None:
        self.events.append((event_type, message, payload))

    def types(self) -> list[str]:
        return [t for t, _, _ in self.events]

    def strings(self) -> list[str]:
        """所有落库内容里的字符串（递归 payload），用来查密钥 / NUL / 越界事件。"""
        out: list[str] = []

        def walk(x) -> None:
            if isinstance(x, str):
                out.append(x)
            elif isinstance(x, dict):
                for k, v in x.items():
                    walk(k)
                    walk(v)
            elif isinstance(x, (list, tuple)):
                for v in x:
                    walk(v)

        walk(self.events)
        return out


def make(tmp_path: Path, mode: str, **kw) -> tuple[RoveExecutor, ExecutionContext, Recorder, Path]:
    rec = Recorder()
    ctx = ExecutionContext(task_id=uuid.uuid4(), attempt=2, title="t",
                           prompt="修一下 bug\n第二行 'quote' $HOME", emit=rec)
    ex = RoveExecutor(command=[sys.executable, str(FAKE_ROVE), mode],
                      workspace_root=tmp_path, **kw)
    ws = tmp_path / str(ctx.task_id) / str(ctx.attempt)
    return ex, ctx, rec, ws


def alive(pid: int) -> bool:
    """注意：没被 wait() 回收的僵尸进程也算"活着"，所以这同时检查了 executor 有没有 reap 子进程。"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def wait_until(cond, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        await asyncio.sleep(0.05)
    return cond()


# ---------- ① 正常路径 ----------

async def test_ok_events_forwarded(tmp_path):
    ex, ctx, rec, _ = make(tmp_path, "ok")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success, result.message
    for t in ("tool_call", "tool_result", "usage", "assistant_text"):
        assert t in rec.types(), f"{t} 没有转发：{rec.types()}"


# ---------- ⑥ env 白名单 / cwd / prompt 走 stdin ----------

async def test_env_whitelist_cwd_and_prompt_via_stdin(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://prod")
    monkeypatch.setenv("AGENTRUNNER_SENTINEL", "leak")
    monkeypatch.setenv("LLM_API_KEY", SECRET)
    monkeypatch.setenv("LLM_MODEL_ID", "fake-model")
    ex, ctx, _, ws = make(tmp_path, "probe")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success, result.message

    probe_file = ws / "probe.json"
    assert probe_file.exists(), "probe.json 不在 workspace_root/task_id/attempt 下：cwd 不对"
    probe = json.loads(probe_file.read_text())
    env = set(probe["env"])
    assert "DATABASE_URL" not in env and "AGENTRUNNER_SENTINEL" not in env, f"env 泄漏：{env}"
    assert {"PATH", "LLM_API_KEY", "LLM_MODEL_ID"} <= env, f"缺必要变量：{env}"
    assert probe["prompt"] == ctx.prompt, "prompt 没有原样经 stdin 送达"
    assert "修一下" not in " ".join(probe["argv"]), "prompt 不该出现在 argv（ps 可见）"


# ---------- ② 不可信输出 ----------

async def test_untrusted_output_does_not_crash_or_leak(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", SECRET)
    ex, ctx, rec, _ = make(tmp_path, "garbage")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success, f"坏行不该让任务失败：{result.message}"

    strings = rec.strings()
    assert "db_drop_everything" not in rec.types(), "未知事件类型被原样落库"
    assert not any("\x00" in s for s in strings), "NUL 字符会让 PG INSERT 失败"
    assert not any(SECRET in s for s in strings), "密钥被落库（之后还会经 SSE 推给前端）"
    assert not any("AFTER_FINISH" in s for s in strings), "run_finished 之后的事件应被忽略"


async def test_stderr_flood_no_deadlock(tmp_path):
    ex, ctx, _, _ = make(tmp_path, "stderr_flood")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success, result.message


# ---------- ④ 终态由 worker 判定 ----------

async def test_agent_reported_failure(tmp_path):
    ex, ctx, _, _ = make(tmp_path, "agent_failed")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert not result.success
    assert "max_steps" in result.message, "应带上 run_finished 里的 reason"


async def test_killed_without_run_finished(tmp_path):
    ex, ctx, _, _ = make(tmp_path, "sigkill")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert not result.success
    assert result.message, "没有 run_finished 也要给出原因（根据 returncode）"


async def test_run_finished_completed_but_killed_by_signal(tmp_path):
    ex, ctx, _, _ = make(tmp_path, "finished_then_sigterm")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert not result.success, "returncode=-15 是事实，run_finished(completed) 只是声明"


# ---------- ⑤ 取消：整个进程组都要死，且不吞 CancelledError ----------

@pytest.mark.parametrize("mode", ["hang", "hang_stubborn"])
async def test_cancel_kills_process_group(tmp_path, mode):
    ex, ctx, _, ws = make(tmp_path, mode, kill_grace=0.5)
    task = asyncio.create_task(ex.run(ctx))
    pids = ws / "pids"
    assert await wait_until(lambda: pids.exists() and pids.read_text(), 5), "假 Rove 没起来"
    rove_pid, tool_pid = map(int, pids.read_text().split())

    started = time.monotonic()
    task.cancel()
    try:
        done, _ = await asyncio.wait({task}, timeout=5)
        assert task in done, "取消后 5s 内 run() 没结束：多半是信号没打到 Rove，在 wait() 上干等"
        elapsed = time.monotonic() - started
        with pytest.raises(asyncio.CancelledError):
            task.result()                             # 取消要继续往外抛，不能被吞掉
        assert not alive(rove_pid), "Rove 还活着（或成了没被 wait 回收的僵尸）"
        assert await wait_until(lambda: not alive(tool_pid), 3), "孙进程（工具）成了孤儿还活着"
        assert elapsed < 0.5 + 2, f"SIGKILL 升级太慢：{elapsed:.1f}s"
    finally:
        for pid in (rove_pid, tool_pid):              # 测试失败时也别留垃圾
            if alive(pid):
                os.kill(pid, 9)
