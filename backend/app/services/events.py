"""任务事件的唯一写入口（S3-D1）。

所有写 task_events 的地方都必须走 append_event，不能直接 session.add(TaskEvent(...))：
序号要在这里分配，SSE 续传才靠得住。
"""

import uuid
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent


class TaskNotFound(LookupError):
    pass


class FencedOut(Exception):
    """fenced=True 时被挡下：任务已经不归这个 attempt（被重派、被回收回 pending、DEAD、已是终态）。

    这是数据库给出的结论，不是 worker 的推断：状态只会往前走，重新认领一定让 attempt +1，
    这一行不会再变回"这个 attempt + RUNNING"。所以收到它的执行可以直接停，不写任何东西。
    """


async def append_event(
    session: AsyncSession,
    task_id: uuid.UUID,
    *,
    attempt: int,
    type: str,
    message: str | None,
    payload: dict[str, Any] | None = None,
    fenced: bool = False,
) -> int:
    """在调用方的事务里给任务追加一条事件，返回分配到的 seq。不 commit，由调用方决定事务边界。

    为什么序号顺序一定等于提交顺序：
      UPDATE tasks SET event_seq = event_seq + 1 会锁住这个任务的行，直到本事务结束。
      同一任务的第二个写入者（S3-D2 的取消接口、S4 的僵尸 worker）执行到这条 UPDATE 时会被挡住，
      等前一个事务提交后，在 READ COMMITTED 下重新读到已提交的最新值再加一。
      所以拿到 N+1 的事务一定在拿到 N 的事务提交之后才能继续，读者按 seq > 游标 读不会越过未提交的事件。
    代价：同一任务的事件写入是串行的。事件事务都很短（写一条就提交），可以接受。
    回滚的事务会把它分配的序号一起回滚，所以 seq 连续、没有空洞（和 BIGSERIAL 不同）。

    fenced=True（S4-D5，只给 worker 的 emit 用）：只有任务还是"这个 attempt + RUNNING"时才写，否则抛 FencedOut。
    条件加在分配 seq 的这条 UPDATE 上：检查和写入是同一条语句，不多一次查询，也没有空隙。
    回收器同时在改这一行时，我们被它的行锁挡住，等它提交后在 READ COMMITTED 下对最新版本重新检查 WHERE。
    只能给 emit 用：回收器的事件和状态在同一个事务里（行已经不是 RUNNING）、stale_write_rejected 故意用旧
    attempt 写，加上条件它们都会写不进去——回收器那条还会把整个事务（包括状态修改）一起拖回滚。
    """
    stmt = update(Task).where(Task.id == task_id)
    if fenced:
        # 两个条件都要：回收回 PENDING、判 DEAD 都不递增 attempt，只有重新认领才 +1
        stmt = stmt.where(Task.attempt == attempt, Task.status == TaskStatus.RUNNING)
    seq = await session.scalar(
        # updated_at 显式写回自己：否则 onupdate=func.now() 会让每条事件都刷新任务的 updated_at
        stmt.values(event_seq=Task.event_seq + 1, updated_at=Task.updated_at).returning(Task.event_seq)
    )
    if seq is None:
        # 0 行有两个原因，日志里要分得开：被挡下是正常的并发结果，任务不存在是 bug 或数据被删
        if fenced and await session.scalar(select(Task.id).where(Task.id == task_id)) is not None:
            raise FencedOut(task_id, attempt)
        raise TaskNotFound(task_id)
    session.add(
        TaskEvent(
            task_id=task_id,
            attempt=attempt,
            seq=seq,
            type=type,
            message=message,
            payload=payload,
        )
    )
    return seq
