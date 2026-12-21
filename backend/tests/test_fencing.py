"""S1-D4 fencing 写回测试：僵尸 worker 的迟到写回必须被拒，且留下 stale_write_rejected 证据。

不跑真实 worker，直接用 SQL 把任务摆到"已被重派"的状态，再以旧 attempt 调用 write_result，
时间线是确定的，不依赖 sleep 或调度运气。
"""

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.models.user import User
from app.worker.terminal import write_result


async def _seed_running(db_session: AsyncSession, attempt: int) -> Task:
    """造一条 running 任务，attempt 直接指定（模拟已被认领 attempt 次）。"""
    db_session.add(User(id=settings.dev_user_id, username="dev"))
    await db_session.flush()
    task = Task(
        title="fence",
        prompt="p",
        user_id=settings.dev_user_id,
        status=TaskStatus.RUNNING,
        attempt=attempt,
    )
    db_session.add(task)
    await db_session.commit()
    return task


async def _reload(engine: AsyncEngine, task_id) -> Task:
    # 新会话读取，避开 db_session 的 identity map 缓存
    async with async_sessionmaker(engine)() as s:
        return (await s.execute(select(Task).where(Task.id == task_id))).scalar_one()


async def test_current_holder_writes_back(engine: AsyncEngine, db_session: AsyncSession) -> None:
    task = await _seed_running(db_session, attempt=1)

    async with async_sessionmaker(engine)() as s:
        ok = await write_result(s, task.id, 1, success=True, message="ok")

    assert ok is True
    reloaded = await _reload(engine, task.id)
    assert reloaded.status == TaskStatus.SUCCEEDED
    assert reloaded.finished_at is not None


async def test_stale_write_rejected_after_reassign(
    engine: AsyncEngine, db_session: AsyncSession
) -> None:
    # A 认领拿到 attempt=1 后卡住；租约过期，任务被重派给 B（attempt=2）
    task = await _seed_running(db_session, attempt=1)
    await db_session.execute(update(Task).where(Task.id == task.id).values(attempt=2))
    await db_session.commit()

    factory = async_sessionmaker(engine)
    async with factory() as s:
        assert await write_result(s, task.id, 2, success=True, message="B done") is True
    async with factory() as s:
        ok = await write_result(s, task.id, 1, success=False, message="A late")

    assert ok is False
    reloaded = await _reload(engine, task.id)
    assert reloaded.status == TaskStatus.SUCCEEDED, "B 的结果被僵尸 A 覆盖了"
    assert reloaded.attempt == 2

    async with factory() as s:
        rejected = (
            await s.execute(
                select(TaskEvent).where(
                    TaskEvent.task_id == task.id, TaskEvent.type == "stale_write_rejected"
                )
            )
        ).scalars().all()
    assert len(rejected) == 1, "被拒的迟到写回没有留下 stale_write_rejected 事件"
    assert rejected[0].attempt == 1, "拒绝事件应记在旧持有者 A（attempt=1）名下"


async def test_stale_write_rejected_while_new_holder_running(
    engine: AsyncEngine, db_session: AsyncSession
) -> None:
    # 上一个用例里 B 已写完（SUCCEEDED），status 条件单独就能拦住 A。
    # 这里 B 还在执行（RUNNING），A 回来写：只有 attempt 条件能拦住它
    task = await _seed_running(db_session, attempt=1)
    await db_session.execute(update(Task).where(Task.id == task.id).values(attempt=2))
    await db_session.commit()

    factory = async_sessionmaker(engine)
    async with factory() as s:
        ok = await write_result(s, task.id, 1, success=True, message="A late")

    assert ok is False
    reloaded = await _reload(engine, task.id)
    assert reloaded.status == TaskStatus.RUNNING, "僵尸 A 把 B 正在执行的任务写成了终态"
    assert reloaded.finished_at is None

    # A 被拒之后，B 仍能正常写回
    async with factory() as s:
        assert await write_result(s, task.id, 2, success=True, message="B done") is True
    assert (await _reload(engine, task.id)).status == TaskStatus.SUCCEEDED


async def test_late_write_does_not_overwrite_cancel(
    engine: AsyncEngine, db_session: AsyncSession
) -> None:
    # A 执行中用户取消：status 变 CANCELLED，但 attempt 不变，仍是 1
    task = await _seed_running(db_session, attempt=1)
    await db_session.execute(
        update(Task).where(Task.id == task.id).values(status=TaskStatus.CANCELLED)
    )
    await db_session.commit()

    async with async_sessionmaker(engine)() as s:
        ok = await write_result(s, task.id, 1, success=True, message="A done")

    assert ok is False
    reloaded = await _reload(engine, task.id)
    assert reloaded.status == TaskStatus.CANCELLED, "取消被 worker 的写回覆盖了"
