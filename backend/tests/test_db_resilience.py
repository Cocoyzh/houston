"""S4-D5 发现 4：执行途中数据库连接断了（PG 重启 / 主从切换 / 连接被杀），任务不能因此失败。

两种故障，都用真实的异常类型：
  ① 连接被服务端断开：pg_terminate_backend 杀掉 worker 的连接（和 PG 重启后连接池里留着死连接一样），
     下一次用这个连接得到 InterfaceError，或者（杀完马上用时）InternalError "another operation is in progress"，
     两者都是 connection_invalidated=True（experiments/s4d5/a2、a6）。按异常类名判断会漏掉后一种
  ② 短暂连不上：下一次建连得到 ConnectionRefusedError（OSError 的子类，没有被包成 DBAPIError，
     experiments/s4d5/a3）。这一种没法在测试里真把 PG 停掉，用替身在 append_event 处抛出

worker 用的 engine 不开 pool_pre_ping，和生产（app/db/session.py）一致。
conftest 里的 engine 开了 pre_ping：它在借出连接时先 ping 一下，死连接会被换掉，故障就复现不出来了。
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.models.user import User
from app.services.events import append_event
from app.worker.db_retry import DbGaveUp
from app.worker.executors.base import ExecutionContext, ExecutionResult, Executor
from app.worker.task import EXECUTORS, execute_task, finish
from app.worker.terminal import write_result
from tests.worker_patch import patch_worker


@pytest.fixture
async def worker_engine():
    eng = create_async_engine(settings.test_database_url)  # 不开 pre_ping，和生产一样
    yield eng
    await eng.dispose()


@pytest.fixture(autouse=True)
def worker_db(worker_engine, monkeypatch):
    patch_worker(monkeypatch, "SessionLocal", async_sessionmaker(worker_engine, expire_on_commit=False))
    monkeypatch.setattr(settings, "cancel_poll_interval", 0.05)
    monkeypatch.setattr(settings, "lease_seconds", 3)
    monkeypatch.setattr(settings, "heartbeat_interval", 0.2)


async def _seed_running(db_session: AsyncSession, executor_type: str) -> Task:
    db_session.add(User(id=settings.dev_user_id, username="dev"))
    await db_session.flush()
    task = Task(title="t", prompt="p", user_id=settings.dev_user_id,
                status=TaskStatus.RUNNING, attempt=1, executor_type=executor_type)  # fmt: skip
    db_session.add(task)
    await db_session.commit()
    return task


async def _state(engine: AsyncEngine, task_id: uuid.UUID):
    async with async_sessionmaker(engine)() as s:
        status, attempt = (await s.execute(select(Task.status, Task.attempt).where(Task.id == task_id))).one()
        events = (
            await s.execute(
                select(TaskEvent.type, TaskEvent.message).where(TaskEvent.task_id == task_id).order_by(TaskEvent.seq)
            )
        ).all()
    return status, attempt, [(e.type, e.message) for e in events]


async def _kill_other_backends(engine: AsyncEngine) -> int:
    """杀掉测试库上除自己以外的所有连接：worker 连接池里的连接全都变成死连接。"""
    async with engine.connect() as conn:
        killed = await conn.scalar(
            text(
                "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
        )
    return int(killed or 0)


class TwoLogsExecutor(Executor):
    """写一条 log → 触发故障 → 再写一条 log → 成功。"""

    name = "two-logs"

    def __init__(self, fault: Callable[[], Awaitable[None]]) -> None:
        self.fault = fault

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        await ctx.emit("log", "before")
        await self.fault()
        await ctx.emit("log", "after")
        return ExecutionResult(success=True, message="ok")


async def _run(task: Task) -> BaseException | None:
    """跑一次 execute_task，返回从它里面逃出来的异常（生产里会被 worker 循环接住、只留一行日志）。"""
    # 不该失败，也不该卡住：给 10 秒远多于需要的时间（几次退避 + 写终态）
    try:
        await asyncio.wait_for(execute_task(task, "w1"), 10)
    except Exception as e:  # noqa: BLE001 测试要看它是什么
        return e
    return None


def _assert_survived(escaped, status, attempt, events) -> None:
    types = [t for t, _ in events]
    logs = [m for t, m in events if t == "log"]
    assert escaped is None, (
        f"异常逃出了 execute_task：{type(escaped).__name__}；此时任务 status={status.value} attempt={attempt}，"
        f"events={types}（worker 循环只记日志，任务停在这里等回收）"
    )
    assert (status, attempt) == (TaskStatus.SUCCEEDED, 1), (
        f"断一次连接，任务没有在 attempt 1 成功：status={status.value} attempt={attempt} events={types}"
    )
    assert logs == ["before", "after"], f"log 丢了或者乱了：{logs}"
    assert types[-1] == "done", f"终态事件不对：{types}"


# ---------- ① 连接被服务端断开 ----------


async def test_emit_survives_server_closed_connection(engine, worker_engine, db_session, monkeypatch):
    killed = []

    async def kill():
        killed.append(await _kill_other_backends(engine))

    monkeypatch.setitem(EXECUTORS, "two-logs", TwoLogsExecutor(kill))
    task = await _seed_running(db_session, "two-logs")

    escaped = await _run(task)

    assert killed and killed[0] >= 1, "前提没成立：没有杀到 worker 的连接"
    _assert_survived(escaped, *await _state(engine, task.id))


# ---------- ② 短暂连不上 ----------


async def test_emit_survives_brief_connection_refused(engine, db_session, monkeypatch):
    """PG 重启的那几秒：建连被拒。替身让 append_event 接下来 3 次都抛 ConnectionRefusedError，之后恢复。"""
    real = append_event
    refuse_left = 0
    refused = 0

    async def flaky_append_event(*args, **kwargs):
        nonlocal refuse_left, refused
        if refuse_left > 0:
            refuse_left -= 1
            refused += 1
            raise ConnectionRefusedError(61, "Connect call failed ('127.0.0.1', 54329)")
        return await real(*args, **kwargs)

    async def go_down():
        nonlocal refuse_left
        refuse_left = 3

    patch_worker(monkeypatch, "append_event", flaky_append_event)
    monkeypatch.setitem(EXECUTORS, "two-logs", TwoLogsExecutor(go_down))
    task = await _seed_running(db_session, "two-logs")

    escaped = await _run(task)

    assert refused >= 1, "前提没成立：替身一次都没抛"
    _assert_survived(escaped, *await _state(engine, task.id))


# ---------- 不该重试的错误：照旧失败，不能被重试吞掉 ----------


async def test_non_retryable_error_still_fails_fast(engine, db_session, monkeypatch):
    """NUL 之类的数据错误（DataError，connection_invalidated=False）重试多少次都一样，应该照旧走入口②。

    事件模型出口会清洗 NUL（S4-D2），这里直接让 append_event 抛一个 DataError 的替身来模拟"数据本身有问题"。
    """
    from sqlalchemy.exc import DataError

    calls = 0
    real = append_event

    async def bad_data(*args, **kwargs):
        nonlocal calls
        if kwargs.get("message") == "after":
            calls += 1
            raise DataError("INSERT ...", {}, Exception("invalid byte sequence"))
        return await real(*args, **kwargs)

    async def nothing():
        return None

    patch_worker(monkeypatch, "append_event", bad_data)
    monkeypatch.setitem(EXECUTORS, "two-logs", TwoLogsExecutor(nothing))
    task = await _seed_running(db_session, "two-logs")

    started = asyncio.get_running_loop().time()
    escaped = await _run(task)
    elapsed = asyncio.get_running_loop().time() - started

    status, attempt, events = await _state(engine, task.id)
    assert escaped is None, f"异常逃出了 execute_task：{escaped!r}"
    assert calls == 1, f"数据错误被重试了 {calls} 次"
    assert (status, attempt) == (TaskStatus.FAILED, 1), f"数据错误应该写 FAILED：{status.value} {[t for t, _ in events]}"
    assert elapsed < 2, f"数据错误应该马上失败，实际用了 {elapsed:.1f} 秒"


# ---------- 提交结果不明：重做写终态要认出自己 ----------


async def test_retried_terminal_write_recognises_its_own_commit(engine, db_session):
    """COMMIT 其实成功了、回复丢了，run_db 重做一遍：rowcount=0，但现在的状态就是我要写的，当成功，不记 stale_write_rejected。"""
    task = await _seed_running(db_session, "x")
    for _ in range(2):  # 第二次就是"回复丢了之后的重做"
        async with async_sessionmaker(engine)() as s:
            assert await write_result(s, task.id, 1, success=True, message="ok") is True
    status, attempt, events = await _state(engine, task.id)
    assert (status, attempt) == (TaskStatus.SUCCEEDED, 1)
    assert [t for t, _ in events] == ["done"], f"重做被当成了迟到写回：{events}"


async def test_terminal_write_gives_up_when_lease_lost(engine, db_session, monkeypatch):
    """赛跑外写终态时数据库一直连不上：租约丢了就放弃，抛 DbGaveUp（execute_task 接住、只记日志），交给回收器。"""
    async def down(*args, **kwargs):
        raise ConnectionRefusedError(61, "Connect call failed")

    lease_lost = asyncio.Event()
    lease_lost.set()
    task = await _seed_running(db_session, "x")
    with pytest.raises(DbGaveUp):
        await asyncio.wait_for(
            finish(lease_lost, down), 2  # 写终态的那一步一直连不上
        )
