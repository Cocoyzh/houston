"""S4-D1 心跳续租。

覆盖：
  ① renew_lease 的 fencing：自己的租约续得上；被重派 / 不是 running 时 rowcount=0
  ② 任务跑得比 TTL 长，租约一直有效（没有心跳时 30 秒后就"过期"了）
  ③ 中途被重派（attempt 1 → 2）：停掉执行、清理做完、不写任何终态
  ④ 清理阶段才丢租约：不打断清理，终态写回交给 fencing 拒绝
  ⑤ 数据库短暂连不上（短于 TTL）：不停
  ⑥ 一直连不上：到本地截止时间就停，不早也不晚
  ⑦ 续租请求卡住不回：也在截止时间停，不会一直等下去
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
from app.services import claiming
from app.worker.executors.base import ExecutionContext, ExecutionResult, Executor
from app.worker.heartbeat import run_heartbeat
from app.worker.task import EXECUTORS, execute_task
from tests.worker_patch import patch_worker

TERMINAL_EVENTS = {"done", "error", "cancelled", "stale_write_rejected"}


@pytest.fixture(autouse=True)
def worker_db(engine, monkeypatch):
    patch_worker(monkeypatch, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(settings, "cancel_poll_interval", 0.05)
    monkeypatch.setattr(settings, "lease_seconds", 0.6)
    monkeypatch.setattr(settings, "heartbeat_interval", 0.1)


async def _seed_running(db_session: AsyncSession, executor_type: str = "x") -> Task:
    db_session.add(User(id=settings.dev_user_id, username="dev"))
    await db_session.flush()
    task = Task(title="t", prompt="p", user_id=settings.dev_user_id,
                status=TaskStatus.RUNNING, attempt=1, executor_type=executor_type)  # fmt: skip
    db_session.add(task)
    await db_session.commit()
    return task


async def _update(engine: AsyncEngine, task_id: uuid.UUID, **values) -> None:
    async with async_sessionmaker(engine)() as s:
        await s.execute(update(Task).where(Task.id == task_id).values(**values))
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


async def _lease_valid(engine: AsyncEngine, task_id: uuid.UUID) -> bool:
    async with async_sessionmaker(engine)() as s:
        return bool(await s.scalar(select(Task.lease_expires_at > func.now()).where(Task.id == task_id)))


async def _wait_lease_set(engine: AsyncEngine, task_id: uuid.UUID) -> None:
    async with asyncio.timeout(5):
        while not await _lease_valid(engine, task_id):
            await asyncio.sleep(0.01)


def _children_left() -> list[str]:
    return [
        t.get_name()
        for t in asyncio.all_tasks()
        if t.get_name().startswith(("run-", "watch-", "lease-", "heartbeat-")) and not t.done()
    ]


class SleepExecutor(Executor):
    """跑 run_for 秒后成功；被取消时在 finally 里花 cleanup 秒"停沙箱"，记下清理有没有被打断。"""

    name = "sleep"

    def __init__(self, run_for: float = 30, cleanup: float = 0.0) -> None:
        self.run_for = run_for
        self.cleanup = cleanup
        self.started = asyncio.Event()
        self.cleanup_started = asyncio.Event()
        self.got_cancelled = False
        self.cleanup_finished = False
        self.cleanup_interrupted = False

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        self.started.set()
        try:
            await asyncio.sleep(self.run_for)
            return ExecutionResult(success=True, message="ok")
        except asyncio.CancelledError:
            self.got_cancelled = True
            raise
        finally:
            self.cleanup_started.set()
            try:
                await asyncio.sleep(self.cleanup)
                self.cleanup_finished = True
            except asyncio.CancelledError:
                self.cleanup_interrupted = True  # 第二次取消打断了 docker stop（S3-D2 场景 B）
                raise


# ---------- ① renew_lease 的 fencing ----------

async def test_renew_lease_is_fenced(engine, db_session):
    task = await _seed_running(db_session)
    session = async_sessionmaker(engine)

    async with session() as s:
        assert await claiming.renew_lease(s, task.id, attempt=1) is True
    assert await _lease_valid(engine, task.id)

    async with session() as s:
        assert await claiming.renew_lease(s, task.id, attempt=0) is False, "别人的 attempt 不能续"

    await _update(engine, task.id, status=TaskStatus.PENDING)
    async with session() as s:
        assert await claiming.renew_lease(s, task.id, attempt=1) is False, "不是 running 不能续"


# ---------- ② 跑得比 TTL 长，租约一直有效 ----------

async def test_lease_stays_valid_beyond_ttl(engine, db_session, monkeypatch):
    ex = SleepExecutor(run_for=1.5)  # TTL 0.6 秒的 2.5 倍
    monkeypatch.setitem(EXECUTORS, "sleep", ex)
    task = await _seed_running(db_session, "sleep")

    runner = asyncio.create_task(execute_task(task, "w1"))
    await _wait_lease_set(engine, task.id)
    samples = []
    while not runner.done():
        samples.append(await _lease_valid(engine, task.id))
        await asyncio.sleep(0.1)
    await runner

    assert len(samples) >= 10 and all(samples), f"运行期间租约出现过过期：{samples}"
    status, _, types = await _state(engine, task.id)
    assert status == TaskStatus.SUCCEEDED and types[-1] == "done"
    assert _children_left() == [], "写完终态后心跳没停"


# ---------- ③ 中途被重派 ----------

async def test_reassigned_task_stops_without_terminal_write(engine, db_session, monkeypatch):
    ex = SleepExecutor(run_for=30, cleanup=0.2)
    monkeypatch.setitem(EXECUTORS, "sleep", ex)
    task = await _seed_running(db_session, "sleep")

    runner = asyncio.create_task(execute_task(task, "w1"))
    await asyncio.wait_for(ex.started.wait(), 5)
    await _wait_lease_set(engine, task.id)
    await _update(engine, task.id, attempt=2)  # 模拟回收器重派给了别人
    await asyncio.wait_for(runner, 2)  # 一个心跳间隔 + 清理，远小于 2 秒

    assert ex.got_cancelled and ex.cleanup_finished, "租约丢了，执行没停或清理没做完"
    status, attempt, types = await _state(engine, task.id)
    assert (status, attempt) == (TaskStatus.RUNNING, 2), "新持有者的状态被动了"
    assert not TERMINAL_EVENTS & set(types), f"丢了租约还写了终态相关的事件：{types}"
    assert _children_left() == []


# ---------- ④ 清理阶段才丢租约 ----------

async def test_lease_lost_during_cleanup_does_not_interrupt_it(engine, db_session, monkeypatch):
    ex = SleepExecutor(run_for=30, cleanup=0.5)  # 清理期间至少有 4 次心跳
    monkeypatch.setitem(EXECUTORS, "sleep", ex)
    task = await _seed_running(db_session, "sleep")

    runner = asyncio.create_task(execute_task(task, "w1"))
    await asyncio.wait_for(ex.started.wait(), 5)
    await _update(engine, task.id, cancel_requested=True)
    await asyncio.wait_for(ex.cleanup_started.wait(), 5)
    await _update(engine, task.id, attempt=2)  # 正在 docker stop 时被重派
    await asyncio.wait_for(runner, 3)

    assert ex.cleanup_finished and not ex.cleanup_interrupted, "心跳丢租约打断了清理"
    status, attempt, types = await _state(engine, task.id)
    assert (status, attempt) == (TaskStatus.RUNNING, 2)
    assert types[-1] == "stale_write_rejected", "CANCELLED 应该由 fencing 拒绝"
    assert _children_left() == []


async def test_lease_kept_alive_during_long_cleanup(engine, db_session, monkeypatch):
    """取消后清理花的时间比 TTL 长：心跳要一直续到写完终态（心跳只放在赛跑里，这里就会过期）。"""
    ex = SleepExecutor(run_for=30, cleanup=1.2)  # TTL 0.6 秒的两倍
    monkeypatch.setitem(EXECUTORS, "sleep", ex)
    task = await _seed_running(db_session, "sleep")

    runner = asyncio.create_task(execute_task(task, "w1"))
    await asyncio.wait_for(ex.started.wait(), 5)
    await _update(engine, task.id, cancel_requested=True)
    await asyncio.wait_for(ex.cleanup_started.wait(), 5)
    samples = []
    while not ex.cleanup_finished:
        samples.append(await _lease_valid(engine, task.id))
        await asyncio.sleep(0.1)
    await asyncio.wait_for(runner, 3)

    assert len(samples) >= 8 and all(samples), f"清理期间租约过期了：{samples}"
    status, _, types = await _state(engine, task.id)
    assert status == TaskStatus.CANCELLED and types[-1] == "cancelled"


# ---------- ⑤⑥⑦ 数据库出问题时的心跳本身 ----------

async def _run_heartbeat(monkeypatch, renew, wait: float) -> tuple[asyncio.Event, float | None]:
    """用替身 renew 跑心跳最多 wait 秒，返回 lease_lost 和它被 set 时距开始的秒数。"""
    monkeypatch.setattr(claiming, "renew_lease", renew)
    loop = asyncio.get_running_loop()
    lease_lost = asyncio.Event()
    start = loop.time()
    hb = asyncio.create_task(run_heartbeat(uuid.uuid4(), 1, lease_lost, start))
    try:
        await asyncio.wait_for(lease_lost.wait(), wait)
        return lease_lost, loop.time() - start
    except TimeoutError:
        return lease_lost, None
    finally:
        hb.cancel()
        await asyncio.gather(hb, return_exceptions=True)


async def test_transient_db_error_keeps_running(monkeypatch):
    calls = 0

    async def flaky(db, task_id, attempt):
        nonlocal calls
        calls += 1
        if calls <= 3:  # 前 0.3 秒连不上，短于 TTL 0.6 秒
            raise ConnectionError("db blip")
        return True

    lease_lost, _ = await _run_heartbeat(monkeypatch, flaky, wait=1.5)
    assert not lease_lost.is_set(), "短暂连不上就停了：误杀"
    assert calls > 4, "恢复以后没有继续续租"


async def test_db_down_stops_at_local_deadline(monkeypatch):
    async def down(db, task_id, attempt):
        raise ConnectionError("db down")

    _, elapsed = await _run_heartbeat(monkeypatch, down, wait=2)
    assert elapsed is not None, "一直连不上也没停"
    assert 0.6 <= elapsed < 0.8, f"应在本地截止时间（0.6 秒）停，实际 {elapsed:.2f} 秒"


async def test_hung_renew_stops_at_local_deadline(monkeypatch):
    async def hung(db, task_id, attempt):
        await asyncio.sleep(3600)  # 数据库不回也不报错

    _, elapsed = await _run_heartbeat(monkeypatch, hung, wait=2)
    assert elapsed is not None and elapsed < 0.8, f"续租请求卡住，心跳跟着卡住了：{elapsed}"
