"""任务事件的"门铃"（S3-D5）：写者 commit 之后调用 notify_task，读者订阅 task_channel。

消息内容不重要，读者收到后按自己的游标去数据库读，所以：
  - 通知重复无害：第二次查出来是空的；
  - 通知丢了无害：读者有兜底超时（settings.sse_notify_timeout），最多晚一会儿；
  - 但必须在 commit 之后发：先发的话，读者被叫醒去查，READ COMMITTED 下看不到还没提交的行，
    查了个空就回去继续等，这次通知就白费了，只能等兜底超时。
"""

import logging
import uuid

from redis.exceptions import RedisError

from app.core.redis import get_redis

logger = logging.getLogger(__name__)


def task_channel(task_id: uuid.UUID) -> str:
    return f"task:{task_id}"


async def notify_task(task_id: uuid.UUID) -> None:
    """尽力而为：失败只记日志，绝不抛出。

    调用时数据已经落库，通知只是让读者早点知道。不能因为 Redis 挂了，
    就让 worker 把一个正常执行的任务判成失败，或者让取消接口返回 500。
    """
    try:
        await get_redis().publish(task_channel(task_id), "1")
    except (RedisError, OSError) as e:
        logger.warning("notify failed task_id=%s: %s: %s", task_id, type(e).__name__, e)
