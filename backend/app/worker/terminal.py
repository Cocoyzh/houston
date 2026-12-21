"""写终态：成功、失败、取消、超时，全部汇到 _write_terminal 这一个出口。

出口里是一条带 fencing 的条件 UPDATE（attempt + RUNNING），和终态事件在同一个事务里。
调用方（task.finish）用 run_db 重试它，所以它要能认出"上一次其实已经写成了"。
"""

import logging
import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.services.events import append_event
from app.services.notify import notify_task
from app.worker.failures import Failure, FailureKind, unspecified

logger = logging.getLogger("app.worker")


async def write_result(
    db: AsyncSession,
    task_id: uuid.UUID,
    attempt: int,
    *,
    success: bool,
    message: str,
    failure: Failure | None = None,
) -> bool:
    """fencing 写回：校验与写入合并成一条条件 UPDATE，返回是否写回成功。

    attempt 是认领时拿到的 fencing token。任务被重派后 attempt 已递增，
    僵尸 worker 的迟到写回 rowcount=0，被拒并记一条 stale_write_rejected 事件。

    失败时 error 事件的 payload 带上分类（S2-D6），和状态更新在同一个事务里：
    fencing 通过才写，不会出现"状态没改成，分类却写进去了"。
    """
    if not success and failure is None:
        failure = unspecified()
    return await _write_terminal(
        db,
        task_id,
        attempt,
        target_status=TaskStatus.SUCCEEDED if success else TaskStatus.FAILED,
        event_type="done" if success else "error",
        message=message,
        payload=failure.to_payload() if failure is not None else None,
    )


async def write_cancelled(db: AsyncSession, task_id: uuid.UUID, attempt: int) -> bool:
    """取消的"事实"（S3-D2）：只在执行器已经退出、沙箱已经停掉之后调用。和成功/失败走同一套 fencing。"""
    return await _write_terminal(
        db,
        task_id,
        attempt,
        target_status=TaskStatus.CANCELLED,
        event_type="cancelled",
        message="任务已取消：执行已停止，沙箱已清理",
    )


async def write_timed_out(db: AsyncSession, task_id: uuid.UUID, attempt: int) -> bool:
    """总超时的"事实"（S3-D3）：和取消一样，只在执行器已经退出、沙箱已经停掉之后调用。"""
    timeout = settings.task_timeout
    return await write_result(
        db,
        task_id,
        attempt,
        success=False,
        message=f"任务超时：运行超过 {timeout:g} 秒，执行已停止，沙箱已清理",
        failure=Failure(FailureKind.TIMEOUT, "task_timeout", {"timeout_s": timeout}),
    )


async def _write_terminal(
    db: AsyncSession,
    task_id: uuid.UUID,
    attempt: int,
    *,
    target_status: TaskStatus,
    event_type: str,
    message: str,
    payload: dict[str, Any] | None = None,
) -> bool:
    """所有终态写回的唯一出口：条件 UPDATE（fencing）+ 终态事件，同一个事务。

    S4-D5：调用方用 run_db 重试它。上一次的 COMMIT 其实成功了、只是回复丢了时，重做会 rowcount=0，
    要认出"现在的状态正是我要写的、attempt 也是我的"，当成功处理，不记 stale_write_rejected。
    SUCCEEDED / FAILED 只有持有者自己写得出来，认出来不会错；CANCELLED 回收器也会用同一个 attempt 写
    （取消 + 租约过期），那种情况也当成成功——结局一样，cancelled 事件由回收器写了。
    """
    result = await db.execute(
        update(Task)
        .where(
            Task.id == task_id,
            Task.attempt == attempt,
            Task.status == TaskStatus.RUNNING,  # 取消不递增 attempt，只靠 attempt 挡不住覆盖 CANCELLED
        )
        .values(status=target_status, finished_at=func.now())
    )

    if result.rowcount == 1:
        # 和状态在同一个事务里：SSE 先读状态、再读事件，看到终态时一定也看得到这条终态事件（done/error/cancelled）
        await append_event(
            db,
            task_id,
            attempt=attempt,
            type=event_type,
            message=message,
            payload=payload,
        )
        await db.commit()
        await notify_task(task_id)
        return True

    # 被拒：再读一次当前状态只为诊断日志（TOCTOU：这已是"现在"的值，不能据此决定重写）
    current = (
        await db.execute(select(Task.status, Task.attempt).where(Task.id == task_id))
    ).one_or_none()
    if current is None:
        logger.error("stale write task_id=%s attempt=%s: task not found", task_id, attempt)
        return False
    if current.attempt == attempt and current.status == target_status:
        logger.info("terminal write already applied task_id=%s attempt=%s status=%s (retry after lost reply)",
                    task_id, attempt, target_status.value)
        return True

    logger.warning(
        "stale write rejected task_id=%s my_attempt=%s current_status=%s current_attempt=%s",
        task_id, attempt, current.status.value, current.attempt,
    )
    # 同一任务的第二个写入者（新持有者同时在写事件）：正是 seq 要靠行锁分配的场景
    await append_event(
        db,
        task_id,
        attempt=attempt,  # 记在发起写回的旧持有者名下，不污染新持有者的事件流
        type="stale_write_rejected",
        message=f"迟到写回被拒：attempt={attempt} 想写 {target_status.value}",
        payload={
            "my_attempt": attempt,
            "current_attempt": current.attempt,
            "current_status": current.status.value,
            "target_status": target_status.value,
        },
    )
    await db.commit()
    await notify_task(task_id)
    return False
