"""S4-D3 worker 级崩溃恢复（对照 reference 的 test_crash_then_resume_from_checkpoint）。

真实链路，只把 Rove 换成 fake_rove 的 ckpt_slow 模式：
  attempt 1 存下 2 份检查点后 worker"崩溃"（协程被取消，不写回）→ 租约过期 → reap_expired 放回 PENDING
  → 重新认领（attempt 2）→ 拷 attempt 1 的工作区 → --resume 启动 → SUCCEEDED。
service、executor、接线各有单测，这里证明它们连起来是通的。
"""

import asyncio
import sys
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_checkpoint import TaskCheckpoint
from app.models.task_event import TaskEvent
from app.models.user import User
from app.services import claiming
from app.worker.executors.rove import RoveExecutor
from app.worker.task import EXECUTORS, execute_task
from tests.executors.test_rove_executor import FAKE_ROVE
from tests.worker_patch import patch_worker


@pytest.fixture
def factory(engine, monkeypatch, tmp_path):
    sm = async_sessionmaker(engine, expire_on_commit=False)
    patch_worker(monkeypatch, "SessionLocal", sm)
    monkeypatch.setattr(settings, "cancel_poll_interval", 0.05)
    monkeypatch.setitem(EXECUTORS, RoveExecutor.name,
                        RoveExecutor([sys.executable, str(FAKE_ROVE), "ckpt_slow"], tmp_path, kill_grace=1))
    return sm


async def test_crash_then_resume_from_checkpoint(factory, tmp_path):
    async with factory() as db:
        db.add(User(id=settings.dev_user_id, username="dev"))
        await db.flush()
        db.add(Task(title="t", prompt="修 bug", user_id=settings.dev_user_id, executor_type="rove"))
        await db.commit()
        first = await claiming.claim(db, "worker-a", strategy="skip_locked")
    assert first.attempt == 1

    runner = asyncio.create_task(execute_task(first, "worker-a"))
    async with factory() as db:
        for _ in range(100):
            n = await db.scalar(select(func.count()).select_from(TaskCheckpoint))
            if n == 2:
                break
            await asyncio.sleep(0.1)
    assert n == 2
    runner.cancel()                                     # 模拟 kill -9：不写终态，租约没人续
    await asyncio.wait({runner})

    async with factory() as db:
        assert (await db.get(Task, first.id)).status == TaskStatus.RUNNING
        await db.execute(update(Task).where(Task.id == first.id)
                         .values(lease_expires_at=func.now() - timedelta(seconds=1)))
        await db.commit()
        assert [r.task_id for r in await claiming.reap_expired(db)] == [first.id]
        second = await claiming.claim(db, "worker-b", strategy="skip_locked")
    assert second.attempt == 2

    await asyncio.wait_for(execute_task(second, "worker-b"), 15)

    async with factory() as db:
        assert (await db.get(Task, first.id)).status == TaskStatus.SUCCEEDED
        events = (await db.scalars(select(TaskEvent).where(TaskEvent.attempt == 2).order_by(TaskEvent.seq))).all()
        rows = (await db.execute(select(TaskCheckpoint.attempt, TaskCheckpoint.seq, TaskCheckpoint.step)
                                 .order_by(TaskCheckpoint.attempt, TaskCheckpoint.seq))).all()
    resumed = next(e.payload for e in events if e.type == "resumed")
    assert (resumed["seq"], resumed["step"], resumed["workspace_reset"]) == (2, 1, False)
    assert any(e.message == "step1.txt=done in attempt 1" for e in events)   # attempt 1 的改动被带过来了
    assert [tuple(r) for r in rows] == [(1, 1, 0), (1, 2, 1), (2, 3, 2)]     # seq、step 都接着往下
    ws1 = tmp_path / str(first.id) / "1"
    assert ws1.is_dir() and not (tmp_path / str(first.id) / "1.artifacts").exists()  # 中断现场原样保留
