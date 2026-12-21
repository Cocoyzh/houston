"""S4-D5 发现 6：任务已经不归我了，旧 worker 的 emit 不能再写进事件流，而且要让执行停下来。

D4 的 E7：worker 被冻住 → 回收 → attempt 2 认领；旧 worker 醒来后事件泵里还有几行 Rove 输出，
emit 没有任何条件，会插进 attempt 2 的事件流。E7 那次没写进去，是调度顺序碰巧救了它。

心跳间隔调到 5 秒：测试窗口里心跳不会发现租约丢了，能挡住旧 emit 的只有 emit 自己。
三种"不归我了"（B1）：
  - reclaimed：被回收后又被别人认领，attempt 变成 2
  - reaped：被回收回 PENDING，attempt 不变（只靠 attempt 挡不住这一种）
  - dead：回收器判了 DEAD，attempt 也不变
"""

import asyncio
import uuid

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.models.user import User
from app.worker.executors.base import ExecutionContext, ExecutionResult, Executor
from app.worker.task import EXECUTORS, execute_task
from tests.worker_patch import patch_worker

LATE_LOGS = 200
LATE_INTERVAL = 0.02  # 不被挡住的话要跑 4 秒


@pytest.fixture(autouse=True)
def worker_db(engine, monkeypatch):
    patch_worker(monkeypatch, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(settings, "cancel_poll_interval", 0.05)
    monkeypatch.setattr(settings, "lease_seconds", 30)
    monkeypatch.setattr(settings, "heartbeat_interval", 5)


async def _seed_running(db_session: AsyncSession, executor_type: str) -> Task:
    db_session.add(User(id=settings.dev_user_id, username="dev"))
    await db_session.flush()
    task = Task(title="t", prompt="p", user_id=settings.dev_user_id,
                status=TaskStatus.RUNNING, attempt=1, executor_type=executor_type)  # fmt: skip
    db_session.add(task)
    await db_session.commit()
    return task


class LateEmitter(Executor):
    """先写一条 log，等测试把任务改成"不归我了"，再接着写一串 log（事件泵里剩下的 Rove 输出）。"""

    name = "late"

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.proceed = asyncio.Event()
        self.late_sent = 0

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        await ctx.emit("log", "mine")
        self.started.set()
        await self.proceed.wait()
        for i in range(LATE_LOGS):
            await ctx.emit("log", f"late-{i}")
            self.late_sent += 1
            await asyncio.sleep(LATE_INTERVAL)
        return ExecutionResult(success=True, message="ok")


SCENARIOS = {
    "reclaimed": dict(status=TaskStatus.RUNNING, attempt=2),
    "reaped": dict(status=TaskStatus.PENDING, worker_id=None, lease_expires_at=None),
    "dead": dict(status=TaskStatus.DEAD, worker_id=None, lease_expires_at=None),
}


async def _snapshot(engine: AsyncEngine, task_id: uuid.UUID):
    async with async_sessionmaker(engine)() as s:
        row = (await s.execute(select(Task.status, Task.attempt).where(Task.id == task_id))).one()
        events = (
            await s.execute(
                select(TaskEvent.attempt, TaskEvent.type, TaskEvent.message)
                .where(TaskEvent.task_id == task_id)
                .order_by(TaskEvent.seq)
            )
        ).all()
    return (row.status, row.attempt), events


async def _wait_first_renew(engine: AsyncEngine, task_id: uuid.UUID) -> None:
    """等心跳的第一次续租完成再改任务：否则第一次续租就拿到 rowcount=0，是心跳停的执行，不是 emit 挡的。"""
    async with asyncio.timeout(5):
        while True:
            async with async_sessionmaker(engine)() as s:
                if await s.scalar(select(Task.lease_expires_at > func.now()).where(Task.id == task_id)):
                    return
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_emit_after_losing_task_is_rejected_and_stops_execution(engine, db_session, monkeypatch, scenario):
    ex = LateEmitter()
    monkeypatch.setitem(EXECUTORS, "late", ex)
    task = await _seed_running(db_session, "late")

    runner = asyncio.create_task(execute_task(task, "w1"))
    await asyncio.wait_for(ex.started.wait(), 5)
    await _wait_first_renew(engine, task.id)

    async with async_sessionmaker(engine)() as s:
        await s.execute(update(Task).where(Task.id == task.id).values(**SCENARIOS[scenario]))
        await s.commit()
    expected = (SCENARIOS[scenario]["status"], SCENARIOS[scenario].get("attempt", 1))
    ex.proceed.set()

    loop = asyncio.get_running_loop()
    started = loop.time()
    done, _ = await asyncio.wait({runner}, timeout=LATE_LOGS * LATE_INTERVAL + 3)
    elapsed = loop.time() - started
    assert done, "执行一直没结束"
    if runner.exception() is not None:
        pytest.fail(f"异常逃出了 execute_task：{runner.exception()!r}")

    state, events = await _snapshot(engine, task.id)
    late = [m for _, t, m in events if t == "log" and m.startswith("late-")]
    assert late == [], f"不归我了还写进去 {len(late)} 条旧 log（前几条 {late[:3]}）"
    assert ex.late_sent == 0, f"emit 被挡住了却没让执行停下：执行器又发了 {ex.late_sent} 条"
    assert elapsed < 1, f"应该在第一条旧 emit 就停，实际过了 {elapsed:.1f} 秒才结束"
    assert state == expected, f"旧 worker 动了任务的状态：{state}，应该保持 {expected}"
    # stale_write_rejected 也不该有：FencedOut 是数据库的结论，收到它就什么都不写，不该再去试着写 FAILED
    terminal = {"done", "error", "cancelled", "stale_write_rejected"}
    assert not [t for a, t, _ in events if a == 1 and t in terminal], (
        f"旧 worker 写了（或者试着写了）终态：{[(a, t) for a, t, _ in events]}"
    )
