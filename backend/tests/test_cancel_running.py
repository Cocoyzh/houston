"""S3-D2 运行中取消：API 写 cancel_requested（意图）→ 看门狗发现 → 取消执行 → 执行的 finally 停完沙箱
→ worker 用 fencing 写 CANCELLED（事实）。

覆盖：
  ① 主路径：取消生效，而且"清理完成"一定发生在"写 CANCELLED"之前
  ② 情况 2：标记写了，但执行先结束 → 以执行结果为准（SUCCEEDED），看门狗不泄漏
  ③ fencing：任务已被重派（attempt 变了），旧 worker 的 CANCELLED 被拒
  ④ 看门狗查库失败不等于"要取消"，下一轮接着查
  ⑤ execute_task 自己被取消：两个子任务都被收拾，取消继续往外抛
  ⑥ 取消落在 emit 的 commit 中途：仍能写下 CANCELLED，execute_task 不抛
  ⑦ 端到端：真的 RoveExecutor + 假 Rove（hang 模式），进程组被杀
"""

import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.models.user import User
from app.services.events import append_event
from app.worker.executors.base import ExecutionContext, ExecutionResult, Executor
from app.worker.executors.rove import RoveExecutor
from app.worker.race import watch_cancel
from app.worker.task import EXECUTORS, execute_task
from tests.worker_patch import patch_worker

FAKE_ROVE = Path(__file__).parent / "executors" / "fake_rove.py"


@pytest.fixture(autouse=True)
def worker_db(engine, monkeypatch):
    """execute_task 和看门狗（race.watch_cancel）都用 SessionLocal（开发库），换成测试库；轮询间隔调短。"""
    patch_worker(monkeypatch, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(settings, "cancel_poll_interval", 0.05)


async def _seed_running(db_session: AsyncSession, executor_type: str) -> Task:
    db_session.add(User(id=settings.dev_user_id, username="dev"))
    await db_session.flush()
    task = Task(title="t", prompt="p", user_id=settings.dev_user_id,
                status=TaskStatus.RUNNING, attempt=1, executor_type=executor_type)  # fmt: skip
    db_session.add(task)
    await db_session.commit()
    return task


async def _request_cancel(engine: AsyncEngine, task_id: uuid.UUID, **extra) -> None:
    async with async_sessionmaker(engine)() as s:
        await s.execute(update(Task).where(Task.id == task_id).values(cancel_requested=True, **extra))
        await s.commit()


async def _state(engine: AsyncEngine, task_id: uuid.UUID) -> tuple[TaskStatus, int, list[str]]:
    async with async_sessionmaker(engine)() as s:
        status, attempt = (
            await s.execute(select(Task.status, Task.attempt).where(Task.id == task_id))
        ).one()
        types = list(
            await s.scalars(
                select(TaskEvent.type).where(TaskEvent.task_id == task_id).order_by(TaskEvent.seq)
            )
        )
    return status, attempt, types


async def _wait_first_heartbeat(engine: AsyncEngine, task_id: uuid.UUID) -> None:
    """种子任务没有租约；第一次续租（心跳一启动就发）把 lease_expires_at 写上。"""
    async with asyncio.timeout(5):
        while True:
            async with async_sessionmaker(engine)() as s:
                if await s.scalar(select(Task.lease_expires_at).where(Task.id == task_id)):
                    return
            await asyncio.sleep(0.01)


def _children_left() -> list[str]:
    return [
        t.get_name()
        for t in asyncio.all_tasks()
        if t.get_name().startswith(("run-", "watch-", "lease-", "heartbeat-")) and not t.done()
    ]


class SlowExecutor(Executor):
    """模拟一个跑很久的执行器：finally 里花一点时间"停沙箱"，并记下清理结束那一刻数据库里的状态。"""

    name = "slow"

    def __init__(self, engine: AsyncEngine, cleanup: float = 0.3) -> None:
        self.engine = engine
        self.cleanup = cleanup
        self.started = asyncio.Event()
        self.got_cancelled = False
        self.status_when_cleaned: TaskStatus | None = None

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        await ctx.emit("log", "slow: started")
        self.started.set()
        try:
            await asyncio.sleep(30)
            return ExecutionResult(success=True, message="不该走到这里")
        except asyncio.CancelledError:
            self.got_cancelled = True
            raise
        finally:
            await asyncio.sleep(self.cleanup)  # 模拟 docker stop + rm
            async with async_sessionmaker(self.engine)() as s:
                self.status_when_cleaned = await s.scalar(
                    select(Task.status).where(Task.id == ctx.task_id)
                )


class InstantExecutor(Executor):
    name = "instant"

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        return ExecutionResult(success=True, message="done")


# ---------- ① 主路径 ----------

async def test_cancel_running_task(engine, db_session, monkeypatch):
    ex = SlowExecutor(engine)
    monkeypatch.setitem(EXECUTORS, "slow", ex)
    task = await _seed_running(db_session, "slow")

    runner = asyncio.create_task(execute_task(task, "w1"))
    await asyncio.wait_for(ex.started.wait(), 5)
    await _request_cancel(engine, task.id)
    await asyncio.wait_for(runner, 5)

    status, _, types = await _state(engine, task.id)
    assert status == TaskStatus.CANCELLED
    assert types[-1] == "cancelled"
    assert ex.got_cancelled, "执行没有收到 CancelledError"
    assert ex.status_when_cleaned == TaskStatus.RUNNING, (
        "清理还没结束状态就变了：只 cancel() 了执行、没等它的 finally 跑完"
    )
    assert _children_left() == []


# ---------- ② 情况 2：执行先结束 ----------

async def test_run_finishing_first_wins_over_cancel_request(engine, db_session, monkeypatch):
    """标记已经写上，但看门狗还没来得及查（间隔 10 秒），执行就结束了：结果如实记成 SUCCEEDED。"""
    monkeypatch.setattr(settings, "cancel_poll_interval", 10.0)
    monkeypatch.setitem(EXECUTORS, "instant", InstantExecutor())
    task = await _seed_running(db_session, "instant")
    await _request_cancel(engine, task.id)

    await asyncio.wait_for(execute_task(task, "w1"), 5)

    status, _, types = await _state(engine, task.id)
    assert status == TaskStatus.SUCCEEDED
    assert types[-1] == "done"
    assert _children_left() == [], "执行赢了之后看门狗没被停掉，会一直查库"


# ---------- ③ fencing ----------

async def test_cancelled_write_is_fenced(engine, db_session, monkeypatch):
    """取消生效前任务已被重派（attempt 1 → 2）：旧 worker 停下来以后，CANCELLED 不能写到新持有者头上。"""
    ex = SlowExecutor(engine, cleanup=0)
    monkeypatch.setitem(EXECUTORS, "slow", ex)
    task = await _seed_running(db_session, "slow")

    runner = asyncio.create_task(execute_task(task, "w1"))
    await asyncio.wait_for(ex.started.wait(), 5)
    # S4-D1 起心跳也会发现重派（走 LEASE_LOST，不写终态）。这里测的是取消路径的 fencing：
    # 等第一次续租做完再改 attempt，下一次续租在 10 秒后，看门狗（0.05 秒）一定先到
    await _wait_first_heartbeat(engine, task.id)
    await _request_cancel(engine, task.id, attempt=2)
    await asyncio.wait_for(runner, 5)

    status, attempt, types = await _state(engine, task.id)
    assert (status, attempt) == (TaskStatus.RUNNING, 2)
    assert "cancelled" not in types
    assert types[-1] == "stale_write_rejected"


# ---------- ④ 看门狗的查库失败 ----------

async def test_watch_query_error_is_retried(engine, db_session, monkeypatch):
    task = await _seed_running(db_session, "slow")
    await _request_cancel(engine, task.id)

    real = async_sessionmaker(engine)
    calls = 0

    def flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("db blip")
        return real()

    patch_worker(monkeypatch, "SessionLocal", flaky)
    # 第一次查询失败不能让它返回（返回 = 赢得赛跑 = 取消任务），第二次查到 true 才返回
    await asyncio.wait_for(watch_cancel(task.id), 5)
    assert calls == 2


# ---------- ⑤ execute_task 自己被取消 ----------

async def test_outer_cancel_stops_both_children(engine, db_session, monkeypatch):
    ex = SlowExecutor(engine, cleanup=0.1)
    monkeypatch.setitem(EXECUTORS, "slow", ex)
    task = await _seed_running(db_session, "slow")

    runner = asyncio.create_task(execute_task(task, "w1"))
    await asyncio.wait_for(ex.started.wait(), 5)
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(runner, 5)

    assert ex.got_cancelled and ex.status_when_cleaned == TaskStatus.RUNNING
    assert _children_left() == []
    status, _, _ = await _state(engine, task.id)
    assert status == TaskStatus.RUNNING, "不是用户取消的，不能写 CANCELLED（留给 S4 回收）"


# ---------- ⑥ 取消落在 emit 中途 ----------

class ChattyExecutor(Executor):
    """不停地写事件：唯一的 await 点就是 emit（append_event + commit），取消几乎一定落在它中间。"""

    name = "chatty"

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        while True:
            await ctx.emit("log", "tick")
            self.started.set()


async def test_cancel_during_emit(engine, db_session, monkeypatch):
    ex = ChattyExecutor()
    monkeypatch.setitem(EXECUTORS, "chatty", ex)
    task = await _seed_running(db_session, "chatty")

    runner = asyncio.create_task(execute_task(task, "w1"))
    await asyncio.wait_for(ex.started.wait(), 5)
    await _request_cancel(engine, task.id)
    await asyncio.wait_for(runner, 5)  # 不抛：旧 db 的收尾不能把整个 execute_task 带崩

    status, _, types = await _state(engine, task.id)
    assert status == TaskStatus.CANCELLED
    assert types[-1] == "cancelled"


# ---------- ⑦ 端到端：真的 RoveExecutor ----------

def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def test_cancel_kills_rove_end_to_end(engine, db_session, monkeypatch, tmp_path):
    """数据库里的一个标记，最终杀掉宿主机上的 Rove 和它起的工具进程（LocalSandbox；容器版见
    tests/executors/test_docker_sandbox.py::test_cancel_stops_container，那里证明 cancel 能删掉容器）。"""
    ex = RoveExecutor([sys.executable, str(FAKE_ROVE), "hang"], tmp_path, kill_grace=0.5)
    monkeypatch.setitem(EXECUTORS, "rove", ex)
    task = await _seed_running(db_session, "rove")
    pids = tmp_path / str(task.id) / "1" / "pids"

    runner = asyncio.create_task(execute_task(task, "w1"))
    for _ in range(100):
        if pids.exists() and pids.read_text():
            break
        await asyncio.sleep(0.05)
    rove_pid, tool_pid = map(int, pids.read_text().split())
    try:
        await _request_cancel(engine, task.id)
        await asyncio.wait_for(runner, 10)

        status, _, types = await _state(engine, task.id)
        assert status == TaskStatus.CANCELLED
        assert types[-1] == "cancelled"
        assert not _alive(rove_pid)
        for _ in range(60):
            if not _alive(tool_pid):
                break
            await asyncio.sleep(0.05)
        assert not _alive(tool_pid), "工具进程成了孤儿"
    finally:
        for pid in (rove_pid, tool_pid):
            if _alive(pid):
                os.kill(pid, 9)
