"""S4-D2 过期回收器 + attempt 上限进 DEAD。

覆盖：
  ① 租约过期 → PENDING，清掉 worker_id / 租约，记 lease_expired 事件；之后能被重新认领，attempt + 1
  ② 租约有效 → 不动
  ③ 和续租抢同一行：续租先拿到锁并提交，回收器等锁后重新判断，0 行（不抢走活着的 worker 的任务）
  ④ 过期 + cancel_requested → CANCELLED，不再重派
  ⑤ 上限边界：attempt = max - 1 → PENDING；attempt = max → DEAD（>= 而不是 >）
  ⑥ 取消优先于熔断：attempt = max 且 cancel_requested → CANCELLED
  ⑦ 两个回收器同时跑：同一个任务只回收一次，只记一条事件
  ⑧ 回收之后旧 worker 的写被 fencing 挡住：放回 pending 后靠 status，重新认领后靠 attempt
  ⑨ 毒任务：每次认领后都"失联"，执行 max_attempts 次后停在 DEAD，不再被认领
  ⑩ 回收循环：一轮查库失败不退出，下一轮照常回收
"""

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.models.user import User
from app.services import claiming
from app.worker import main
from app.worker.terminal import write_result
from tests.worker_patch import patch_worker

MAX = 3


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "max_attempts", MAX)


async def _seed(
    db_session: AsyncSession,
    *,
    attempt: int = 1,
    expired: bool = True,
    cancel_requested: bool = False,
) -> uuid.UUID:
    """造一个 RUNNING 任务。租约用数据库时钟写：expired 时已过期 5 秒，否则还剩 30 秒。"""
    if await db_session.get(User, settings.dev_user_id) is None:
        db_session.add(User(id=settings.dev_user_id, username="dev"))
        await db_session.flush()
    offset = timedelta(seconds=-5 if expired else 30)
    task = Task(title="t", prompt="p", user_id=settings.dev_user_id, executor_type="mock",
                status=TaskStatus.RUNNING, attempt=attempt, worker_id="worker-a",
                lease_expires_at=func.now() + offset, cancel_requested=cancel_requested)  # fmt: skip
    db_session.add(task)
    await db_session.commit()
    return task.id


async def _row(engine: AsyncEngine, task_id: uuid.UUID):
    async with async_sessionmaker(engine)() as s:
        return (
            await s.execute(
                select(
                    Task.status, Task.attempt, Task.worker_id, Task.lease_expires_at, Task.finished_at
                ).where(Task.id == task_id)
            )
        ).one()


async def _events(engine: AsyncEngine, task_id: uuid.UUID) -> list[tuple[str, int]]:
    async with async_sessionmaker(engine)() as s:
        rows = await s.execute(
            select(TaskEvent.type, TaskEvent.attempt)
            .where(TaskEvent.task_id == task_id)
            .order_by(TaskEvent.seq)
        )
        return [(r.type, r.attempt) for r in rows]


async def _reap(engine: AsyncEngine) -> list[claiming.Reaped]:
    async with async_sessionmaker(engine)() as s:
        return await claiming.reap_expired(s)


async def _expire(engine: AsyncEngine, task_id: uuid.UUID) -> None:
    """模拟持有它的 worker 被 kill -9：没人续租，租约到期。"""
    async with async_sessionmaker(engine)() as s:
        await s.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(lease_expires_at=func.now() - timedelta(seconds=1))
        )
        await s.commit()


# ① ②
async def test_expired_goes_back_to_pending_and_can_be_reclaimed(engine, db_session):
    task_id = await _seed(db_session)

    reaped = await _reap(engine)

    assert reaped == [claiming.Reaped(task_id, 1, TaskStatus.PENDING)]
    status, attempt, worker_id, lease, finished = await _row(engine, task_id)
    assert (status, attempt, worker_id, lease, finished) == (TaskStatus.PENDING, 1, None, None, None)
    assert await _events(engine, task_id) == [("lease_expired", 1)]

    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        again = await claiming.claim_skip_locked(s, "worker-b")
    assert (again.id, again.attempt, again.worker_id) == (task_id, 2, "worker-b")


async def test_valid_lease_is_left_alone(engine, db_session):
    task_id = await _seed(db_session, expired=False)

    assert await _reap(engine) == []
    assert (await _row(engine, task_id)).status == TaskStatus.RUNNING
    assert await _events(engine, task_id) == []


async def test_terminal_task_with_stale_lease_is_left_alone(engine, db_session):
    """终态写回不清 lease_expires_at，所以 WHERE 里的 status = RUNNING 不只是为了命中部分索引：
    少了它，一个早就 SUCCEEDED 的任务会因为"租约过期"被放回队列重跑。"""
    task_id = await _seed(db_session)
    async with async_sessionmaker(engine)() as s:
        await s.execute(update(Task).where(Task.id == task_id).values(status=TaskStatus.SUCCEEDED))
        await s.commit()

    assert await _reap(engine) == []
    assert (await _row(engine, task_id)).status == TaskStatus.SUCCEEDED


# ③
async def test_renew_holding_the_row_lock_wins(engine, db_session):
    """心跳先拿到行锁（续租还没提交），回收器的 UPDATE 只能排队。

    心跳提交后，回收器在 READ COMMITTED 下重新读最新版本、重新判断 WHERE：
    lease_expires_at < now() 已不成立，0 行。去掉这个条件，活着的 worker 的任务就会被收走。
    """
    task_id = await _seed(db_session)

    async with async_sessionmaker(engine)() as hb:
        renewed = await hb.execute(
            update(Task)
            .where(Task.id == task_id, Task.attempt == 1, Task.status == TaskStatus.RUNNING)
            .values(lease_expires_at=func.now() + timedelta(seconds=30))
        )
        assert renewed.rowcount == 1  # 拿到了行锁，事务还开着

        reaper = asyncio.create_task(_reap(engine))
        await asyncio.sleep(0.3)
        assert not reaper.done(), "回收器应该卡在行锁上，等心跳的事务结束"
        await hb.commit()

    assert await asyncio.wait_for(reaper, 5) == []
    assert (await _row(engine, task_id)).status == TaskStatus.RUNNING
    assert await _events(engine, task_id) == []


# ④
async def test_expired_with_cancel_requested_is_cancelled_not_redispatched(engine, db_session):
    task_id = await _seed(db_session, cancel_requested=True)

    reaped = await _reap(engine)

    assert reaped == [claiming.Reaped(task_id, 1, TaskStatus.CANCELLED)]
    status, _, worker_id, lease, finished = await _row(engine, task_id)
    assert (status, worker_id, lease) == (TaskStatus.CANCELLED, None, None)
    assert finished is not None
    assert await _events(engine, task_id) == [("cancelled", 1)]

    async with async_sessionmaker(engine)() as s:
        assert await claiming.claim_skip_locked(s, "worker-b") is None


# ⑤
@pytest.mark.parametrize(
    ("attempt", "expected", "event"),
    [(MAX - 1, TaskStatus.PENDING, "lease_expired"), (MAX, TaskStatus.DEAD, "dead")],
)
async def test_attempt_cap_boundary(engine, db_session, attempt, expected, event):
    task_id = await _seed(db_session, attempt=attempt)

    assert await _reap(engine) == [claiming.Reaped(task_id, attempt, expected)]
    status, _, _, _, finished = await _row(engine, task_id)
    assert status == expected
    assert (finished is not None) == (expected == TaskStatus.DEAD)
    assert await _events(engine, task_id) == [(event, attempt)]


# ⑥
async def test_cancel_beats_attempt_cap(engine, db_session):
    task_id = await _seed(db_session, attempt=MAX, cancel_requested=True)

    assert await _reap(engine) == [claiming.Reaped(task_id, MAX, TaskStatus.CANCELLED)]


# ⑦
async def test_concurrent_reapers_reap_once(engine, db_session):
    task_ids = {await _seed(db_session) for _ in range(5)}

    a, b = await asyncio.gather(_reap(engine), _reap(engine))

    reaped = [r.task_id for r in a + b]
    assert sorted(reaped) == sorted(task_ids), "每个任务恰好被回收一次"
    for task_id in task_ids:
        assert await _events(engine, task_id) == [("lease_expired", 1)]


# ⑧
async def test_old_worker_is_fenced_before_and_after_reclaim(engine, db_session):
    task_id = await _seed(db_session)
    await _reap(engine)

    # 放回 pending 后、重新认领前：attempt 还是 1，挡住旧 worker 的是 status 条件
    async with async_sessionmaker(engine)() as s:
        assert await claiming.renew_lease(s, task_id, attempt=1) is False
        assert await write_result(s, task_id, 1, success=True, message="late") is False

    async with async_sessionmaker(engine)() as s:
        await claiming.claim_skip_locked(s, "worker-b")

    # 重新认领后：status 又是 RUNNING，挡住旧 worker 的是 attempt 条件
    async with async_sessionmaker(engine)() as s:
        assert await claiming.renew_lease(s, task_id, attempt=1) is False
        assert await write_result(s, task_id, 1, success=True, message="late") is False

    status, attempt, worker_id, _, _ = await _row(engine, task_id)
    assert (status, attempt, worker_id) == (TaskStatus.RUNNING, 2, "worker-b")


# ⑨
async def test_poison_task_stops_at_dead_after_max_attempts(engine, db_session):
    """每次认领后 worker 都失联（kill -9、或像 S2-D6 的 NUL bug 那样卡住）：执行 MAX 次，然后进 DEAD。"""
    if await db_session.get(User, settings.dev_user_id) is None:
        db_session.add(User(id=settings.dev_user_id, username="dev"))
        await db_session.flush()
    task = Task(title="t", prompt="p", user_id=settings.dev_user_id, executor_type="x")
    db_session.add(task)
    await db_session.commit()

    outcomes = []
    for _ in range(MAX + 2):  # 多给两轮机会，证明 DEAD 之后不会再被认领
        async with async_sessionmaker(engine)() as s:
            claimed = await claiming.claim_skip_locked(s, "worker-x")
        if claimed is None:
            break
        await _expire(engine, task.id)
        outcomes += [r.status for r in await _reap(engine)]

    assert outcomes == [TaskStatus.PENDING] * (MAX - 1) + [TaskStatus.DEAD]
    status, attempt, _, _, _ = await _row(engine, task.id)
    assert (status, attempt) == (TaskStatus.DEAD, MAX)
    assert [t for t, _ in await _events(engine, task.id)] == ["lease_expired"] * (MAX - 1) + ["dead"]


# ⑩
async def test_reaper_loop_survives_a_failed_round(engine, db_session, monkeypatch):
    patch_worker(monkeypatch, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(settings, "reaper_interval", 0.05)
    real = claiming.reap_expired
    calls = 0

    async def flaky(db):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("db down")
        return await real(db)

    monkeypatch.setattr(claiming, "reap_expired", flaky)
    task_id = await _seed(db_session)

    stop = asyncio.Event()
    loop_task = asyncio.create_task(main._reaper_loop(stop))
    try:
        async with asyncio.timeout(5):
            while (await _row(engine, task_id)).status != TaskStatus.PENDING:
                await asyncio.sleep(0.02)
    finally:
        stop.set()
        await asyncio.wait_for(loop_task, 5)
    assert calls >= 2


# ⑪ 取消接口和回收器抢同一行
async def _cancel_while_reaper_holds_lock(engine, client, task_id, reap_to: TaskStatus):
    """模拟回收器：开着事务把任务从 RUNNING 改成 reap_to（拿着行锁、没提交），这时用户调取消接口。"""
    async with async_sessionmaker(engine)() as reaper:
        await reaper.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(status=reap_to, worker_id=None, lease_expires_at=None)
        )
        cancel = asyncio.create_task(client.post(f"/tasks/{task_id}/cancel"))
        await asyncio.sleep(0.3)
        assert not cancel.done(), "取消接口应该卡在回收器的行锁上"
        await reaper.commit()
    return await asyncio.wait_for(cancel, 5)


async def test_cancel_racing_reaper_back_to_pending_succeeds(engine, db_session, client):
    """回收器把任务放回 pending 的同时用户取消：pending 的任务是可以取消的，应该得到 CANCELLED。

    现在的两条 UPDATE 会漏：第一条（WHERE status=PENDING）按快照看到 RUNNING，不匹配，不等锁直接 0 行；
    第二条（WHERE status=RUNNING）等锁后按新版本 PENDING 重新判断，也是 0 行 → 误报 409。
    """
    task_id = await _seed(db_session, expired=False)

    resp = await _cancel_while_reaper_holds_lock(engine, client, task_id, TaskStatus.PENDING)

    assert resp.status_code == 200, resp.text
    assert (await _row(engine, task_id)).status == TaskStatus.CANCELLED
    async with async_sessionmaker(engine)() as s:
        assert await claiming.claim_skip_locked(s, "worker-b") is None, "取消后不能再被认领"


async def test_cancel_racing_reaper_to_dead_is_409(engine, db_session, client):
    """对照：回收器把任务判了 DEAD，取消接口返回 409 才是对的（终态不能再取消）。"""
    task_id = await _seed(db_session, expired=False, attempt=MAX)

    resp = await _cancel_while_reaper_holds_lock(engine, client, task_id, TaskStatus.DEAD)

    assert resp.status_code == 409, resp.text
    assert (await _row(engine, task_id)).status == TaskStatus.DEAD
