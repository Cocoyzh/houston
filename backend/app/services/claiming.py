import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.services.events import append_event
from app.services.notify import notify_task
from app.services.state_machine import assert_can_transition

logger = logging.getLogger("app.claiming")


def _now() -> datetime:
    return datetime.now(UTC)


def _set_running(task: Task) -> None:
    assert_can_transition(task.status, TaskStatus.RUNNING)
    task.status = TaskStatus.RUNNING
    task.attempt += 1
    task.started_at = _now()


async def claim_naive(db: AsyncSession, worker_id: str) -> Task | None:
    """W2-D1 朴素认领：先 SELECT 查出最早一条 pending 任务，再修改属性并 commit。

    注意：在并发多 Worker 下，两个 Worker 会在同一个时间窗口内 SELECT 到同一行并都成功提交，
    导致同一个任务被重复执行（将在 W2-D2 复现，并在 W2-D3/D4 修复）。
    """
    stmt = (
        select(Task)
        .where(Task.status == TaskStatus.PENDING)
        .order_by(Task.created_at)
        .limit(1)
    )
    task = (await db.execute(stmt)).scalar_one_or_none()
    if task is None:
        return None

    _set_running(task)
    await db.commit()
    await db.refresh(task)
    return task


async def claim_conditional(db: AsyncSession, worker_id: str) -> Task | None:
    """S1-D2 方案A：先 SELECT 候选 id（不加锁），再用条件更新抢占。

    裁决发生在 UPDATE 上：两个 worker 选中同一行时，后到的 UPDATE 会阻塞在行锁上，
    待前者提交后（READ COMMITTED）重新取最新行版本、重新判断 WHERE，此时 status 已是 running，
    于是更新 0 行——抢输方拿到 None，而不是覆盖对方的结果。
    """
    candidate = (
        select(Task.id)
        .where(Task.status == TaskStatus.PENDING)
        .order_by(Task.created_at)
        .limit(1)
    )
    task_id = (await db.execute(candidate)).scalar_one_or_none()
    if task_id is None:
        return None

    stmt = (
        update(Task)
        .where(Task.id == task_id, Task.status == TaskStatus.PENDING)
        .values(
            status=TaskStatus.RUNNING,
            attempt=Task.attempt + 1,  # 数据库端自增，不在 Python 里读-改-写
            started_at=func.now(),
        )
        .returning(Task)
    )
    task = (await db.execute(stmt)).scalar_one_or_none()
    await db.commit()

    if task is None:
        logger.info("claim lost: worker=%s task_id=%s", worker_id, task_id)
    return task


async def claim_skip_locked(
    db: AsyncSession, worker_id: str, lease_seconds: float | None = None
) -> Task | None:
    """S1-D3 方案B：SELECT ... FOR UPDATE SKIP LOCKED 锁住一行，同一事务内改为 running 并写入租约。

    裁决发生在 SELECT 上：行锁保证同一时刻只有一个事务持有该行，被别人锁住的行直接跳过，
    抢输方不排队、也不空转，而是拿到下一行。锁在 commit 时释放，之后靠 status=running 防重复认领；
    worker 若在 commit 后崩溃，任务会停在 running，由 lease_expires_at 交给 S4 的回收器判断。

    每人的并发上限（S5-D3）：已有 max_running_per_user 个任务在跑的用户，他的任务这次不领，留在 pending。
    数字直接从 tasks 表数，不在 Redis 里加减：worker 被 kill -9 时没人去减，而这里等回收器改了状态，数字就对了。

    这是软上限：两个 worker 同时认领时，互相看不到对方还没提交的 running，可能多跑一两个（不会超过 worker 总数）。
    SKIP LOCKED 只保证领到不同的任务，不管这个。上限只为公平，偶尔超一点没有损失；要严格就得让同一用户的认领排队加锁。
    """
    if lease_seconds is None:
        lease_seconds = settings.lease_seconds
    # 满额用户的名单。和外层查询无关，整条 SQL 只算一次；写成"对每个候选任务数一遍它的主人在跑几个"
    # 结果一样，但有 10 万个任务排队时要 266 ms，这样写是 18 ms（2026-12-14）。
    full_users = (
        select(Task.user_id)
        .where(Task.status == TaskStatus.RUNNING)
        .group_by(Task.user_id)
        .having(func.count() >= settings.max_running_per_user)
    )
    # autobegin：这条 SELECT 隐式开启事务，行锁一直持有到下面的 commit
    candidate = (
        select(Task.id)
        # NOT IN 的名单里有 NULL 就一行都查不到；user_id 列不允许为空，所以安全
        .where(Task.status == TaskStatus.PENDING, Task.user_id.not_in(full_users))
        .order_by(Task.created_at, Task.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    task_id = (await db.execute(candidate)).scalar_one_or_none()
    if task_id is None:
        await db.commit()  # 结束只读事务，不留 idle in transaction
        return None

    # 行已被本事务锁住，status 不会再被别人改；保留条件只作防御
    stmt = (
        update(Task)
        .where(Task.id == task_id, Task.status == TaskStatus.PENDING)
        .values(
            status=TaskStatus.RUNNING,
            attempt=Task.attempt + 1,
            started_at=func.now(),
            worker_id=worker_id,
            # 租约用数据库时钟计算，和回收器的 now() 比较时不受 worker 机器时钟偏差影响
            lease_expires_at=func.now() + timedelta(seconds=lease_seconds),
        )
        .returning(Task)
    )
    task = (await db.execute(stmt)).scalar_one()
    await db.commit()
    return task


async def renew_lease(
    db: AsyncSession, task_id, attempt: int, lease_seconds: float | None = None
) -> bool:
    """S4-D1 心跳续租：把租约往后推一个 TTL。返回 False 表示租约已经不是我的了。

    续租本身也是一次写，和终态写回一样带 fencing 条件：
      - attempt 不等：任务已被重派给别人（不带这个条件，僵尸会替新持有者续租，新持有者死了也回收不了）
      - status 不是 running：已被回收回 pending，或者已经是终态
    和回收器的"过期就重派"抢的是同一行：两条 UPDATE 由行锁排队，后到的在 READ COMMITTED 下
    重新读最新版本、重新判断 WHERE。租约过期但还没被回收时续租会成功，这没问题：还没人接手。
    """
    if lease_seconds is None:
        lease_seconds = settings.lease_seconds
    result = await db.execute(
        update(Task)
        .where(Task.id == task_id, Task.attempt == attempt, Task.status == TaskStatus.RUNNING)
        .values(lease_expires_at=func.now() + timedelta(seconds=lease_seconds))
        .execution_options(synchronize_session=False)  # 只改一列，不需要同步 identity map 里的对象
    )
    await db.commit()  # 短事务：now() 取的是事务开始时刻，事务一长到期时间就算早了
    return result.rowcount == 1


@dataclass(frozen=True)
class Reaped:
    task_id: uuid.UUID
    attempt: int  # 被回收的那一次执行的 attempt（认领才 +1，回收不改）
    status: TaskStatus  # 回收器把它送去的出口：PENDING / DEAD / CANCELLED


# 出口 → (事件类型, 消息模板)。消息里的 {attempt}、{max_attempts} 由 reap_expired 填
_REAP_EVENTS: dict[TaskStatus, tuple[str, str]] = {
    TaskStatus.PENDING: (
        "lease_expired",
        "第 {attempt} 次执行的租约过期（worker 失联），任务放回队列等待重新认领",
    ),
    TaskStatus.DEAD: (
        "dead",
        "这一轮执行了 {tries} 次，每次 worker 都失联，达到上限 {max_attempts}，不再重试，需要人工排查",
    ),
    TaskStatus.CANCELLED: (
        "cancelled",
        "任务已取消：执行它的 worker 已失联，不再重新执行（它的沙箱容器可能还在，留给孤儿容器清理）",
    ),
}


async def reap_expired(db: AsyncSession, max_attempts: int | None = None) -> list[Reaped]:
    """S4-D2 回收器的一轮：把租约过期的 RUNNING 任务送去三个出口之一，返回这一轮回收了哪些。

    一条条件 UPDATE 同时完成判断和修改，不"先 SELECT 再按 id 改"：
      - 和续租抢同一行时，由行锁排队、WHERE 裁决（READ COMMITTED 下等到锁后重新读最新版本、重新判断）。
        心跳先提交 → 租约已续上，lease_expires_at < now() 不再成立 → 跳过；回收先提交 → 续租看到
        status 不是 RUNNING → rowcount 0 → worker 停手。两边恰好一个赢（experiments 见 S4-D2 journal）。
      - 多个 worker 的回收器同时跑也安全：后到的重新判断时 status 已不是 RUNNING，0 行。
      - 一步完成就不需要再带"我看到的 attempt"：中间没有可以被别人插进来的空隙。
    出口顺序（CASE 按顺序取第一个成立的）：
      1. cancel_requested → CANCELLED：用户明确的意图，优先于熔断；放回队列会把用户取消的任务再跑一遍。
         等锁期间 API 刚写下 cancel_requested 的话，CASE 读到的是新值（实验验证过）。
      2. 这一轮执行次数 >= max_attempts → DEAD：毒任务熔断。执行次数 = attempt - turn_start_attempt
         （P0.5：attempt 跨轮累计，直接用 attempt 比的话，聊到第 3 轮刚开始就会被判死）。
      3. 否则 → PENDING：交给正常认领，认领时 attempt + 1，旧 worker 的写由 fencing 挡住
         （放回后、重新认领前靠 status 条件；重新认领后靠 attempt 条件）。
    状态和事件在同一个事务里，commit 之后再发通知（和 _write_terminal 同一套规矩）。
    """
    if max_attempts is None:
        max_attempts = settings.max_attempts

    status_type = Task.__table__.c.status.type

    def _status(s: TaskStatus):
        # 带上列的类型：SQLAlchemy 才会把枚举转成库里的枚举名（'DEAD'），而不是当成普通字符串
        return literal(s, type_=status_type)

    turn_attempts = Task.attempt - Task.turn_start_attempt  # 这一轮已经执行了几次
    outcome = case(
        (Task.cancel_requested.is_(True), _status(TaskStatus.CANCELLED)),
        (turn_attempts >= max_attempts, _status(TaskStatus.DEAD)),
        else_=_status(TaskStatus.PENDING),
    )
    finished_at = case(
        (Task.cancel_requested.is_(True), func.now()),
        (turn_attempts >= max_attempts, func.now()),
        else_=None,
    )
    rows = (
        await db.execute(
            update(Task)
            # status = RUNNING 必须写在这里：部分索引 ix_tasks_running_lease_expires_at 靠它命中
            .where(Task.status == TaskStatus.RUNNING, Task.lease_expires_at < func.now())
            .values(
                status=outcome,
                finished_at=finished_at,
                # 清掉"属于谁"的痕迹：pending 的任务上留着旧 worker_id，排查时会被误导
                worker_id=None,
                lease_expires_at=None,
            )
            .returning(Task.id, Task.attempt, Task.status, Task.turn_start_attempt)
            .execution_options(synchronize_session=False)
        )
    ).all()

    reaped = [Reaped(r.id, r.attempt, r.status) for r in rows]
    for r, row in zip(reaped, rows):
        event_type, template = _REAP_EVENTS[r.status]
        tries = r.attempt - row.turn_start_attempt
        await append_event(
            db,
            r.task_id,
            attempt=r.attempt,  # 记在被回收的那一次名下
            type=event_type,
            message=template.format(attempt=r.attempt, tries=tries, max_attempts=max_attempts),
            payload={"attempt": r.attempt, "turn_attempts": tries, "max_attempts": max_attempts,
                     "outcome": r.status.value},
        )
    await db.commit()

    for r in reaped:
        await notify_task(r.task_id)
    return reaped


STRATEGIES = {
    "naive": claim_naive,
    "conditional": claim_conditional,
    "skip_locked": claim_skip_locked,
}


async def claim(db: AsyncSession, worker_id: str, strategy: str = "naive") -> Task | None:
    """按策略名称认领任务（W2-D3/D4 将在此扩展 conditional 与 skip_locked 策略）"""
    fn = STRATEGIES[strategy]
    return await fn(db, worker_id)
