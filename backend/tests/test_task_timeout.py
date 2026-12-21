"""S3-D3 总超时：执行、看门狗、总超时三方赛跑，超时先到 → 停完沙箱 → 写 FAILED（kind=timeout）。

覆盖（对应验收 ①–④，外加两个边界）：
  ① 到点被停掉：FAILED，error 事件里 failure_kind=timeout、retryable=False、facts 带上限
  ② 写终态时执行器的清理已经做完（D2 的规则在超时这条路上同样成立）
  ③ 执行器自己抛出的 TimeoutError 不算总超时：走入口②，kind=unknown
  ④ 取消和超时都想停：谁先到听谁的，只有一个终态事件
  ⑤ 执行在期限内跑完：照常 SUCCEEDED，看门狗不泄漏
  ⑥ 超时落在 emit 的 commit 中途：仍能写下终态，execute_task 不抛
  ⑦ 端到端：真的 RoveExecutor + 假 Rove（hang 模式），超时后进程组被杀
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
from app.worker.executors.base import ExecutionContext, ExecutionResult, Executor
from app.worker.executors.rove import RoveExecutor
from app.worker.task import EXECUTORS, execute_task
from tests.worker_patch import patch_worker

FAKE_ROVE = Path(__file__).parent / "executors" / "fake_rove.py"
TERMINAL = {"done", "error", "cancelled"}


@pytest.fixture(autouse=True)
def worker_db(engine, monkeypatch):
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


async def _request_cancel(engine: AsyncEngine, task_id: uuid.UUID) -> None:
    async with async_sessionmaker(engine)() as s:
        await s.execute(update(Task).where(Task.id == task_id).values(cancel_requested=True))
        await s.commit()


async def _final(engine: AsyncEngine, task_id: uuid.UUID) -> tuple[TaskStatus, list[TaskEvent]]:
    async with async_sessionmaker(engine)() as s:
        status = await s.scalar(select(Task.status).where(Task.id == task_id))
        events = list(
            await s.scalars(select(TaskEvent).where(TaskEvent.task_id == task_id).order_by(TaskEvent.seq))
        )
    return status, events


def _children_left() -> list[str]:
    return [
        t.get_name() for t in asyncio.all_tasks()
        if t.get_name().startswith(("run-", "watch-", "lease-", "heartbeat-")) and not t.done()
    ]  # fmt: skip


class SlowExecutor(Executor):
    """一直跑；被取消后在 finally 里花 cleanup 秒"停沙箱"，并记下清理结束那一刻数据库里的状态。"""

    name = "slow"

    def __init__(self, engine: AsyncEngine, cleanup: float = 0.2) -> None:
        self.engine = engine
        self.cleanup = cleanup
        self.started = asyncio.Event()
        self.cleanup_started = asyncio.Event()
        self.status_when_cleaned: TaskStatus | None = None

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        self.started.set()
        try:
            await asyncio.sleep(30)
            return ExecutionResult(success=True, message="不该走到这里")
        finally:
            self.cleanup_started.set()
            await asyncio.sleep(self.cleanup)  # 模拟 docker stop + rm
            async with async_sessionmaker(self.engine)() as s:
                self.status_when_cleaned = await s.scalar(select(Task.status).where(Task.id == ctx.task_id))


# ---------- ① ② 主路径 ----------

async def test_timeout_stops_task_and_classifies(engine, db_session, monkeypatch):
    monkeypatch.setattr(settings, "task_timeout", 0.3)
    ex = SlowExecutor(engine)
    monkeypatch.setitem(EXECUTORS, ex.name, ex)
    task = await _seed_running(db_session, ex.name)

    await asyncio.wait_for(execute_task(task, "w1"), 5)

    status, events = await _final(engine, task.id)
    assert status == TaskStatus.FAILED
    last = events[-1]
    assert last.type == "error"
    assert last.payload["failure_kind"] == "timeout"
    assert last.payload["retryable"] is False
    assert last.payload["facts"] == {"timeout_s": 0.3}
    assert ex.status_when_cleaned == TaskStatus.RUNNING, (
        "清理结束时状态已经不是 RUNNING：终态比沙箱先'停'"
    )
    assert _children_left() == []


# ---------- ③ 执行器自己的 TimeoutError ----------

class OwnTimeoutExecutor(Executor):
    """模拟执行器内部某次网络读超时、没接住，异常漏了出来。"""

    name = "own_timeout"

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        await asyncio.sleep(0.05)
        raise TimeoutError("socket read timed out")


async def test_executor_timeout_error_is_not_task_timeout(engine, db_session, monkeypatch):
    monkeypatch.setattr(settings, "task_timeout", 30.0)
    monkeypatch.setitem(EXECUTORS, OwnTimeoutExecutor.name, OwnTimeoutExecutor())
    task = await _seed_running(db_session, OwnTimeoutExecutor.name)

    await asyncio.wait_for(execute_task(task, "w1"), 5)

    status, events = await _final(engine, task.id)
    assert status == TaskStatus.FAILED
    assert events[-1].payload["failure_kind"] == "unknown", "执行器漏出的 TimeoutError 被当成了总超时"
    assert events[-1].payload["reason"] == "TimeoutError"


# ---------- ④ 取消和超时都想停 ----------

async def test_cancel_before_deadline_wins(engine, db_session, monkeypatch):
    """取消先到：记 CANCELLED。清理期间期限也过了，但比赛已经结束，不会再改判成超时。"""
    monkeypatch.setattr(settings, "task_timeout", 0.4)
    ex = SlowExecutor(engine, cleanup=0.6)  # 清理拖过期限
    monkeypatch.setitem(EXECUTORS, ex.name, ex)
    task = await _seed_running(db_session, ex.name)

    runner = asyncio.create_task(execute_task(task, "w1"))
    await asyncio.wait_for(ex.started.wait(), 5)
    await _request_cancel(engine, task.id)
    await asyncio.wait_for(runner, 5)

    status, events = await _final(engine, task.id)
    assert status == TaskStatus.CANCELLED
    assert [e.type for e in events if e.type in TERMINAL] == ["cancelled"]


async def test_deadline_before_cancel_wins(engine, db_session, monkeypatch):
    """超时先到：记 FAILED/timeout。清理期间用户又点了取消，只留下意图，不产生第二个终态。"""
    monkeypatch.setattr(settings, "task_timeout", 0.2)
    ex = SlowExecutor(engine, cleanup=0.4)
    monkeypatch.setitem(EXECUTORS, ex.name, ex)
    task = await _seed_running(db_session, ex.name)

    runner = asyncio.create_task(execute_task(task, "w1"))
    await asyncio.wait_for(ex.cleanup_started.wait(), 5)  # 超时已经赢了，执行正在清理
    await _request_cancel(engine, task.id)
    await asyncio.wait_for(runner, 5)

    status, events = await _final(engine, task.id)
    assert status == TaskStatus.FAILED
    terminal = [e for e in events if e.type in TERMINAL]
    assert [e.type for e in terminal] == ["error"]
    assert terminal[0].payload["failure_kind"] == "timeout"


# ---------- ⑤ 期限内跑完 ----------

class QuickExecutor(Executor):
    name = "quick"

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        await asyncio.sleep(0.05)
        return ExecutionResult(success=True, message="done")


async def test_finishing_within_deadline_succeeds(engine, db_session, monkeypatch):
    monkeypatch.setattr(settings, "task_timeout", 5.0)
    monkeypatch.setitem(EXECUTORS, QuickExecutor.name, QuickExecutor())
    task = await _seed_running(db_session, QuickExecutor.name)

    await asyncio.wait_for(execute_task(task, "w1"), 5)

    status, events = await _final(engine, task.id)
    assert status == TaskStatus.SUCCEEDED
    assert events[-1].type == "done"
    assert _children_left() == [], "执行赢了之后看门狗没被停掉"


# ---------- ⑥ 超时落在 emit 中途 ----------

class ChattyExecutor(Executor):
    """不停地写事件：唯一的 await 点就是 emit（append_event + commit），超时几乎一定落在它中间。"""

    name = "chatty"

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        while True:
            await ctx.emit("log", "tick")


async def test_timeout_during_emit(engine, db_session, monkeypatch):
    monkeypatch.setattr(settings, "task_timeout", 0.3)
    monkeypatch.setitem(EXECUTORS, ChattyExecutor.name, ChattyExecutor())
    task = await _seed_running(db_session, ChattyExecutor.name)

    await asyncio.wait_for(execute_task(task, "w1"), 5)  # 不抛：旧 db 的收尾不能带崩 execute_task

    status, events = await _final(engine, task.id)
    assert status == TaskStatus.FAILED
    assert events[-1].type == "error"
    assert events[-1].payload["failure_kind"] == "timeout"


# ---------- ⑦ 端到端：真的 RoveExecutor ----------

def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def test_timeout_kills_rove_end_to_end(engine, db_session, monkeypatch, tmp_path):
    """一个挂住不动的 Rove（LocalSandbox）：到点后 Rove 和它起的工具进程都被杀，任务记成超时。"""
    monkeypatch.setattr(settings, "task_timeout", 1.0)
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
        await asyncio.wait_for(runner, 10)

        status, events = await _final(engine, task.id)
        assert status == TaskStatus.FAILED
        assert events[-1].payload["failure_kind"] == "timeout"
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
