"""S4-D5：worker 写库的重试。数据库闪断（重启、主从切换、连接被杀）时，一次写失败不该让任务失败。

心跳（S4-D1）早就是这个模式：每次一个新的短 session、失败了下一轮再来、截止时间由租约决定。
这里把它抽出来，给 emit、检查点存取、写终态用。D4 里活下来的组件（心跳、看门狗、回收器、认领）
都是"每次操作一个 session + 重试"，死掉的（emit、检查点、写终态）共用一个长 session、不重试。

什么时候能重试（experiments/s4d5/a2、a3、a6 验证过）：
  - DBAPIError 且 connection_invalidated=True：连接断了。类型可能是 InterfaceError，也可能是
    InternalError（断开后马上用，asyncpg 报 "another operation is in progress"），所以按这个属性判断，不按类名
  - OSError：建连被拒（ConnectionRefusedError 不会被 SQLAlchemy 包成 DBAPIError）、连接被重置、建连超时
    （TimeoutError 也是 OSError 的子类）
  其他的都不重试：IntegrityError、DataError（NUL、超长）重试多少次都一样，PendingRollbackError 说明用法有 bug。

什么时候停（A5）：
  - 赛跑里（emit、检查点）：不数次数、不自己放弃，一直重试，等赛跑把它取消。
    自己抛普通异常的话，执行会以异常结束，入口②去写 FAILED；而这时数据库里可能还是"RUNNING + 我的 attempt"
    （过期了、回收器还没来），fencing 拦不住，任务被错判成失败。CancelledError 不是 Exception，下面接不住它。
  - 赛跑外（写终态）：没人会来取消，传 give_up=lease_lost.is_set，租约丢了就放弃，抛 DbGaveUp。

重试的前提是这次操作可以重做（A4）：提交结果不明时（COMMIT 发出去了、没收到回复），重做可能写第二遍。
emit 接受一条重复事件；写终态靠"现在的状态就是我要写的"认出自己（_write_terminal）。
不处理卡住（数据库不回也不报错）：那要靠超时，D6。
"""

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger("app.worker")

T = TypeVar("T")

BASE_DELAY = 0.1
MAX_DELAY = 2.0  # 心跳间隔 10 秒、TTL 30 秒：退避到 2 秒封顶，恢复后最多晚 2 秒写上


class DbGaveUp(Exception):
    """赛跑外的写库，重试到租约丢了也没写成：任务的结局交给回收器。"""


def is_retryable(e: BaseException) -> bool:
    if isinstance(e, DBAPIError):
        return bool(e.connection_invalidated)
    return isinstance(e, OSError)


async def run_db(
    sessionmaker: async_sessionmaker[AsyncSession],
    op: Callable[[AsyncSession], Awaitable[T]],
    *,
    what: str,
    give_up: Callable[[], bool] | None = None,
) -> T:
    """在一个新 session 里执行 op(session)，连接类错误就换一个新 session 重来。

    op 要自己 commit：事务边界属于操作本身。每次都是新 session：旧的那个在连接断开后
    处于"必须先 rollback"的状态（PendingRollbackError），复用它只会接着报错。
    退避用 full jitter（在 0 到上限之间均匀随机）：PG 恢复的那一刻，所有 worker 不会对齐成一起重连。
    """
    tries = 0
    while True:
        try:
            async with sessionmaker() as s:
                return await op(s)
        except Exception as e:
            if not is_retryable(e):
                raise
            tries += 1
            if give_up is not None and give_up():
                raise DbGaveUp(f"{what}：重试 {tries} 次没写成，租约已丢") from e
            delay = random.uniform(0, min(MAX_DELAY, BASE_DELAY * 2 ** (tries - 1)))
            logger.warning("%s failed (%s), retry #%d in %.2fs", what, type(e).__name__, tries, delay)
        await asyncio.sleep(delay)
