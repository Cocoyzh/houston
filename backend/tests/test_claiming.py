"""S1-D2/D3 认领并发测试：N 个会话同时抢 pending 任务，每个任务只能被一个会话抢到。

用 asyncio.Barrier 把竞态窗口"钉死"：每个会话执行完第一条 SQL（SELECT 候选）后在屏障处等待，
直到所有会话都选中了同一行才一起往下走。这样结果不依赖调度运气，每次都在最坏交错下运行。
"""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.user import User
from app.services import claiming

N_WORKERS = 10


async def _seed_one_task(db_session: AsyncSession) -> Task:
    db_session.add(User(id=settings.dev_user_id, username="dev"))
    await db_session.flush()
    task = Task(title="抢我", prompt="p", user_id=settings.dev_user_id)
    db_session.add(task)
    await db_session.commit()
    return task


def _pause_after_first_execute(session: AsyncSession, barrier: asyncio.Barrier) -> None:
    """包装 session.execute：第一条语句（SELECT 候选）执行完后在屏障处等待其他会话。"""
    original = session.execute
    calls = 0

    async def execute(*args, **kwargs):
        nonlocal calls
        result = await original(*args, **kwargs)
        calls += 1
        if calls == 1:
            await barrier.wait()
        return result

    session.execute = execute  # type: ignore[method-assign]


async def _race(engine: AsyncEngine, strategy: str) -> list[Task | None]:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    barrier = asyncio.Barrier(N_WORKERS)

    async def one(i: int) -> Task | None:
        async with factory() as session:
            _pause_after_first_execute(session, barrier)
            return await claiming.claim(session, f"w{i}", strategy=strategy)

    return await asyncio.gather(*(one(i) for i in range(N_WORKERS)))


async def _reload(engine: AsyncEngine, task_id) -> Task:
    async with async_sessionmaker(engine)() as s:
        return (await s.execute(select(Task).where(Task.id == task_id))).scalar_one()


async def test_conditional_claim_single_winner(engine: AsyncEngine, db_session: AsyncSession) -> None:
    task = await _seed_one_task(db_session)

    results = await _race(engine, "conditional")

    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    assert winners[0].id == task.id
    assert winners[0].attempt == 1

    row = await _reload(engine, task.id)
    assert row.status == TaskStatus.RUNNING
    assert row.attempt == 1


async def test_cancel_inside_claim_window_wins(
    engine: AsyncEngine, db_session: AsyncSession, client
) -> None:
    """D1 的取消竞态：worker 已选中候选、尚未 UPDATE 时用户取消。取消返回 200，则任务绝不能进入 running。"""
    task = await _seed_one_task(db_session)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    in_window, resume = asyncio.Event(), asyncio.Event()

    async def worker() -> Task | None:
        async with factory() as session:
            original = session.execute
            calls = 0

            async def execute(*args, **kwargs):
                nonlocal calls
                result = await original(*args, **kwargs)
                calls += 1
                if calls == 1:  # SELECT 候选之后、条件 UPDATE 之前
                    in_window.set()
                    await resume.wait()
                return result

            session.execute = execute  # type: ignore[method-assign]
            return await claiming.claim(session, "w0", strategy="conditional")

    worker_task = asyncio.create_task(worker())
    await in_window.wait()
    resp = await client.post(f"/tasks/{task.id}/cancel")
    resume.set()
    claimed = await worker_task

    assert resp.status_code == 200
    assert claimed is None
    assert (await _reload(engine, task.id)).status == TaskStatus.CANCELLED


async def test_skip_locked_claims_distinct_tasks(engine: AsyncEngine, db_session: AsyncSession) -> None:
    """S1-D3 方案B：10 个会话抢 3 个任务，每个任务恰好被认领一次，并写入 worker_id 与租约。

    屏障同时证明了"不排队"：每个会话执行完 SELECT ... FOR UPDATE SKIP LOCKED 后才到屏障，
    此时 3 个赢家还持有行锁。若 SELECT 会等锁（去掉 SKIP LOCKED），等锁的会话永远到不了屏障，
    持锁的会话又在屏障处等它们——死锁，下面的 timeout 会让测试失败而不是挂住。
    """
    db_session.add(User(id=settings.dev_user_id, username="dev"))
    await db_session.flush()
    tasks = [Task(title=f"t{i}", prompt="p", user_id=settings.dev_user_id) for i in range(3)]
    db_session.add_all(tasks)
    await db_session.commit()

    async with asyncio.timeout(5):
        results = await _race(engine, "skip_locked")

    winners = [r for r in results if r is not None]
    assert len(winners) == 3
    assert {w.id for w in winners} == {t.id for t in tasks}  # 不重复，也不遗漏

    for w in winners:
        row = await _reload(engine, w.id)
        assert row.status == TaskStatus.RUNNING
        assert row.attempt == 1
        assert row.worker_id == w.worker_id and row.worker_id.startswith("w")
        # 两个 now() 取的都是事务开始时间，所以差值精确等于租约时长
        assert row.lease_expires_at - row.started_at == timedelta(seconds=settings.lease_seconds)


@pytest.mark.xfail(strict=True, reason="对照组：朴素认领在同一窗口下会产生多个赢家")
async def test_naive_claim_single_winner(engine: AsyncEngine, db_session: AsyncSession) -> None:
    await _seed_one_task(db_session)

    results = await _race(engine, "naive")

    assert len([r for r in results if r is not None]) == 1
