"""四方赛跑：执行、看门狗（取消）、租约丢失、总超时，谁先结束听谁的。

输家一律"cancel + 等它结束"（cancel_and_wait），保证写终态之前沙箱已经停干净。
"""

import asyncio
import logging
import uuid
from enum import Enum

from sqlalchemy import select

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.task import Task
from app.worker.executors.base import ExecutionContext, ExecutionResult, Executor

logger = logging.getLogger("app.worker")


class Stopped(Enum):
    """执行没有自己结束，而是被平台停下的原因。"""

    CANCELLED = "cancelled"  # 看门狗先到：用户要求取消（S3-D2）
    TIMED_OUT = "timed_out"  # 总超时先到（S3-D3）
    LEASE_LOST = "lease_lost"  # 心跳发现租约丢了（S4-D1）：任务已经不归我，不写终态


async def run_until_stopped(
    executor: Executor, ctx: ExecutionContext, lease_lost: asyncio.Event
) -> ExecutionResult | Stopped:
    """执行、看门狗、租约丢失、总超时四方赛跑。返回执行结果，或者被停下的原因。执行器抛出的异常原样传出。

    租约丢失这个选手只是在等 lease_lost 这个 Event，真正续租的心跳在更外层（execute_task），
    要覆盖赛跑结束后的清理和写终态；赛跑结束后才丢租约，就没人等这个 Event 了，交给写终态时的 fencing。

    总超时用 asyncio.wait 的 timeout 参数做，是比赛里的第三个选手；没有在外面再包一层 asyncio.timeout。
    原因：外层 timeout 到点时会再发一次取消，赢家是谁的信息就丢了（看门狗刚赢、正在收尾时超时到点，
    外层只能看到一个 TimeoutError）；还得用 cm.expired() 去分辨执行器自己抛出的 TimeoutError。
    做成选手以后，谁先到只在这一处判定；执行器抛出的 TimeoutError 只是普通异常，走入口②。
    asyncio.wait 的计时基于 loop.time()，也就是 monotonic，不受系统改时间影响。

    收尾规则：赢家定了之后，输家一律"cancel + 等它结束"，自己被取消时也一样（cancel_and_wait）。
      - 执行赢：停掉看门狗，否则它会对一个已结束的任务一直查库（协程泄漏）。
      - 看门狗或超时赢：停掉执行，等它的 finally 停完沙箱，之后才能写终态。
        只调 cancel() 不等，状态会比容器先"停"（experiments/s3d2/race_order.py）。
    已知限制：我们自己不会二次取消执行，但 asyncio.run 退出时会直接取消所有剩下的 task，
    那条路仍可能截断清理（场景 B），残留交给 S4 的 reconcile。
    """
    run_t = asyncio.create_task(executor.run(ctx), name=f"run-{ctx.task_id}")
    watch_t = asyncio.create_task(watch_cancel(ctx.task_id), name=f"watch-{ctx.task_id}")
    lease_t = asyncio.create_task(lease_lost.wait(), name=f"lease-{ctx.task_id}")
    done: set[asyncio.Task] = set()
    try:
        done, _ = await asyncio.wait(
            {run_t, watch_t, lease_t},
            timeout=settings.task_timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        # 不管怎么离开（赢家已定，或者 execute_task 自己被取消），都先把子任务停干净
        await cancel_and_wait(run_t, watch_t, lease_t)

    if not run_t.cancelled():
        # 执行自己结束了，包括和其他选手同时结束的情况：以执行的结果为准（任务真跑完了就如实记录）。
        # 租约丢了也一样交给写终态：fencing 决定写不写得进去。
        # 执行器抛出的异常在这里重新抛出，走 execute_task 的入口②
        return run_t.result()
    # 同时到时租约丢失优先：任务已经不归我，取消/超时的终态写了也会被 fencing 拒
    if lease_t in done:
        return Stopped.LEASE_LOST
    return Stopped.CANCELLED if watch_t in done else Stopped.TIMED_OUT


async def watch_cancel(task_id: uuid.UUID) -> None:
    """看门狗：每隔 cancel_poll_interval 查一次 cancel_requested，看到 true 就返回，否则一直循环。

    每轮一个短 session：不能和执行共用 execute_task 的 db（AsyncSession 不能被两个协程同时使用），
    也不能整个循环共用一个 session（会一直 idle in transaction，占着连接、挡住 VACUUM）。
    """
    while True:
        await asyncio.sleep(settings.cancel_poll_interval)
        try:
            async with SessionLocal() as s:
                requested = await s.scalar(select(Task.cancel_requested).where(Task.id == task_id))
        except Exception:
            # 查询失败不能当成"要取消"，也不能让看门狗退出（退出会被 asyncio.wait 当成赢家）：记日志，下一轮再查
            logger.exception("cancel watch query failed task_id=%s, retrying", task_id)
            continue
        if requested:
            return


async def cancel_and_wait(*tasks: asyncio.Task) -> None:
    """取消还没结束的子任务，并等它们真正结束（finally 跑完）。

    等的过程中自己又被取消（worker 关停、外层再来一次取消）时不放手：先记下来，接着等，等完再把取消抛出去。
      - 不能放手：子任务是独立的 task，我们走了它照样在后台清理，外层就会在容器停掉之前写终态
        （tests/test_timeout_race.py）。
      - 也不能再 cancel 子任务一次：第二个 CancelledError 会打断它 finally 里正在进行的 docker stop
        （experiments/s3d2/cancel_basics.py 场景 B）。
    代价：外层的取消要等清理做完才生效。清理本身有上限（sandbox 的 stop 每一步都带超时），所以不会一直等下去。

    用 asyncio.wait 而不是 await t：await t 会把 t 的 CancelledError 抛给我们，分不清是 t 被取消了还是我们被取消了。
    asyncio.wait 不抛子任务的异常，只在当前任务自己被取消时才抛。
    """
    for t in tasks:
        if not t.done():
            t.cancel()
    pending = set(tasks)
    interrupted: asyncio.CancelledError | None = None
    while pending:
        try:
            _, pending = await asyncio.wait(pending)
        except asyncio.CancelledError as e:
            interrupted = e  # 不是吞掉：等子任务结束后原样抛出
    if interrupted is not None:
        raise interrupted
