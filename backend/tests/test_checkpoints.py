"""S4-D3 检查点存取：fencing INSERT、每个 attempt 只留 3 份、取"之前 attempt 的最新一份"。

并发那个用例是 experiments/s4d3/checkpoint_fencing.py 的场景 B：去掉 FOR SHARE 它会失败。
"""

import asyncio

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_checkpoint import TaskCheckpoint
from app.models.user import User
from app.services.checkpoints import latest_checkpoint, save_checkpoint


async def _seed(db: AsyncSession, *, status=TaskStatus.RUNNING, attempt=1) -> Task:
    db.add(User(id=settings.dev_user_id, username="dev"))
    await db.flush()
    task = Task(title="t", prompt="p", user_id=settings.dev_user_id, status=status, attempt=attempt,
                executor_type="rove")
    db.add(task)
    await db.commit()
    return task


async def _save(db: AsyncSession, task: Task, attempt: int, seq: int, step: int = 0) -> bool:
    ok = await save_checkpoint(db, task.id, attempt=attempt, seq=seq, step=step,
                               data=f"ckpt-{attempt}-{seq}".encode(), sha256="x" * 64)
    await db.commit()
    return ok


async def _seqs(db: AsyncSession, task: Task) -> list[tuple[int, int]]:
    rows = await db.execute(select(TaskCheckpoint.attempt, TaskCheckpoint.seq)
                            .where(TaskCheckpoint.task_id == task.id)
                            .order_by(TaskCheckpoint.attempt, TaskCheckpoint.seq))
    return [tuple(r) for r in rows]


async def test_save_when_attempt_is_mine_and_running(db_session):
    task = await _seed(db_session)
    assert await _save(db_session, task, 1, 1, step=4)
    cp = await latest_checkpoint(db_session, task.id, before_attempt=2)
    assert (cp.attempt, cp.seq, cp.step, cp.data) == (1, 1, 4, b"ckpt-1-1")


@pytest.mark.parametrize("status, attempt", [
    (TaskStatus.RUNNING, 2),      # 已被重派：attempt 不是我的了
    (TaskStatus.PENDING, 1),      # 已被回收，还没人认领
    (TaskStatus.CANCELLED, 1),    # 已终态
    (TaskStatus.DEAD, 1),
])
async def test_fencing_rejects_stale_writer(db_session, status, attempt):
    task = await _seed(db_session, status=status, attempt=attempt)
    assert not await _save(db_session, task, 1, 1)
    assert await _seqs(db_session, task) == []


async def test_keeps_last_three_per_attempt(db_session):
    task = await _seed(db_session)
    for seq in range(1, 6):
        assert await _save(db_session, task, 1, seq)
    await db_session.execute(update(Task).where(Task.id == task.id).values(attempt=2))
    await db_session.commit()
    for seq in range(6, 8):                              # seq 跨 attempt 连续
        assert await _save(db_session, task, 2, seq)
    # attempt 2 的写入不会删掉 attempt 1 的
    assert await _seqs(db_session, task) == [(1, 3), (1, 4), (1, 5), (2, 6), (2, 7)]


async def test_duplicate_seq_is_ignored(db_session):
    task = await _seed(db_session)
    assert await _save(db_session, task, 1, 1)
    assert not await _save(db_session, task, 1, 1)       # 不抛 IntegrityError，事务也没坏
    assert await _save(db_session, task, 1, 2)


async def test_latest_prefers_newer_attempt_and_skips_current(db_session):
    task = await _seed(db_session)
    await _save(db_session, task, 1, 9)
    await db_session.execute(update(Task).where(Task.id == task.id).values(attempt=2))
    await db_session.commit()
    await _save(db_session, task, 2, 3)                  # seq 比 attempt 1 的小，也应该排在前面

    assert (await latest_checkpoint(db_session, task.id, before_attempt=3)).attempt == 2
    assert (await latest_checkpoint(db_session, task.id, before_attempt=2)).seq == 9  # 不读当前 attempt 的
    assert await latest_checkpoint(db_session, task.id, before_attempt=1) is None


async def test_attempt_without_checkpoint_falls_back_to_earlier(db_session):
    task = await _seed(db_session, attempt=3)
    db_session.add(TaskCheckpoint(task_id=task.id, attempt=1, seq=4, step=2, data=b"a1", sha256="x" * 64))
    await db_session.commit()
    cp = await latest_checkpoint(db_session, task.id, before_attempt=3)   # attempt 2 一份都没写
    assert (cp.attempt, cp.seq) == (1, 4)


async def test_reaper_waits_for_inflight_checkpoint(engine: AsyncEngine, db_session):
    """旧 worker 的 INSERT 已执行未提交，回收器的 UPDATE 必须等它，回收后读得到这份检查点。"""
    task = await _seed(db_session)
    factory = async_sessionmaker(engine)
    async with factory() as writer, factory() as reaper:
        assert await save_checkpoint(writer, task.id, attempt=1, seq=9, step=0, data=b"d", sha256="x" * 64)

        async def reap():
            await reaper.execute(update(Task).where(Task.id == task.id, Task.status == TaskStatus.RUNNING)
                                 .values(status=TaskStatus.PENDING))
            await reaper.commit()

        pending = asyncio.create_task(reap())
        await asyncio.sleep(0.3)
        assert not pending.done(), "回收器没有被挡住：fencing INSERT 少了 FOR SHARE"
        await writer.commit()
        await asyncio.wait_for(pending, 5)

    cp = await latest_checkpoint(db_session, task.id, before_attempt=2)
    assert cp is not None and cp.seq == 9


async def test_worker_wiring_roundtrip_and_session_survives_db_error(engine: AsyncEngine, db_session, monkeypatch):
    """checkpoint_factory：attempt 1 存、attempt 2 取；存的时候数据库报了不可重试的错，要抛出来，后面的 emit 还能用。

    S4-D5 起每次写库都是新 session（db_retry），上一次的失败不会留在下一次用的 session 里。
    """
    from app.worker.context import checkpoint_factory, emit_factory
    from tests.worker_patch import patch_worker

    patch_worker(monkeypatch, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    task = await _seed(db_session)
    save, _ = checkpoint_factory(task.id, 1)
    assert await save(1, 0, b"{}", "x" * 64)
    with pytest.raises(Exception):
        # 必须是服务端报的错才会打坏事务：超出 int4 这类错 asyncpg 在客户端编码参数时就拦下了，
        # 语句根本没发出去。varchar(64) 的长度只有 PG 自己检查。DataError 不可重试，要马上抛出
        await asyncio.wait_for(save(2, 0, b"{}", "x" * 65), 5)
    await emit_factory(task.id, 1)("log", "还能写")

    _, load = checkpoint_factory(task.id, 2)
    cp = await load()
    assert (cp.attempt, cp.seq) == (1, 1)
