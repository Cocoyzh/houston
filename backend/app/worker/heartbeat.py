"""心跳（S4-D1）：执行一个任务期间在后台续租，租约丢了就 set lease_lost，赛跑里的租约选手随之获胜。"""

import asyncio
import logging
import uuid

from app.core.config import settings
from app.db.session import SessionLocal
from app.services import claiming

logger = logging.getLogger("app.worker")


async def run_heartbeat(
    task_id: uuid.UUID, attempt: int, lease_lost: asyncio.Event, since: float
) -> None:
    """心跳（S4-D1）：每隔 heartbeat_interval 续租一次，租约丢了就 lease_lost.set() 并退出。

    since：最近一次"写租约"的请求发出的时刻（loop.time()，单调时钟），开始时是认领请求发出的时刻。
    本地截止时间 = since + lease_seconds。从发出算而不是从收到响应算：数据库的 now() 取在执行 SQL 时，
    比我们收到响应早，从收到算会把截止时间估晚，等我们以为还有效时，别人可能已经接手了。

    续租的三种结果：
      - rowcount=1：续上了，截止时间往后推
      - rowcount=0：确定丢了（被重派 / 被回收回 pending / 已是终态）→ 停
      - 抛异常（连不上、超时）：不知道还在不在。没到截止时间就下一轮重试；过了截止时间，
        数据库里的租约一定已经过期，别人随时可能接手 → 当作丢了，停
    每次续租最多等到"下一次该续租的时刻"和"截止时间"中较早的那个：数据库卡住不回时，
    也不会一直等过截止时间还不知道。

    只记日志，不写事件：截止时间过了的那一支恰恰是数据库连不上的时候，写事件本身就会失败。
    第一次续租立刻发，不先睡：尽早用一次成功的续租建立本地截止时间。
    """
    loop = asyncio.get_running_loop()
    interval = settings.heartbeat_interval
    deadline = since + settings.lease_seconds
    while True:
        sent = loop.time()
        try:
            async with asyncio.timeout_at(min(sent + interval, deadline)):
                async with SessionLocal() as s:
                    renewed = await claiming.renew_lease(s, task_id, attempt)
        except Exception as e:
            if loop.time() >= deadline:
                logger.warning(
                    "lease lost task_id=%s attempt=%s reason=renew_failed_past_deadline error=%r",
                    task_id, attempt, e,
                )
                lease_lost.set()
                return
            logger.warning("heartbeat failed task_id=%s attempt=%s, retrying: %r", task_id, attempt, e)
        else:
            if not renewed:
                logger.warning("lease lost task_id=%s attempt=%s reason=fenced_rowcount_0", task_id, attempt)
                lease_lost.set()
                return
            deadline = sent + settings.lease_seconds
        await asyncio.sleep(max(0.0, min(sent + interval, deadline) - loop.time()))
