"""Redis 客户端（S3-D5）。用于 pub/sub 通知和限流计数（S5-D3），都不是业务数据：数据库仍是唯一真相源。

所以 Redis 不可用时一切照常，只是慢一些：写者 publish 失败只记日志，读者退化成定时查库。
为了让"不可用"尽快被发现、不拖慢调用方（publish 在 worker 写事件的路径上），客户端改了三处默认值。
Redis 不可用分两种，实测（2026-11-26，redis-py 8.2，本机）：
  - 端口没人监听（容器停了）：connection refused 立即返回，默认配置也是 0 秒失败，下面的配置都用不上；
  - 连上了但不回话（Redis 卡死、网络黑洞、本机代理接管了连接）：每次读都要等满 socket_timeout，
    默认还会重试约 10 次、指数退避。默认配置下一次 publish 实测 59 秒才失败，改成下面的配置后是 1 秒。
所以：
  - socket_timeout 1 秒（默认 5 秒）：单次读写最多等这么久。不影响订阅：get_message(timeout=N) 用自己的超时；
  - socket_connect_timeout 1 秒（默认 5 秒）：TCP 握手最多等这么久；
  - retry 关掉：通知是尽力而为，失败一次就算了，读者有兜底超时；限流失败就放行。
"""

import asyncio

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from app.core.config import settings

_client: Redis | None = None
_loop: asyncio.AbstractEventLoop | None = None


def get_redis() -> Redis:
    """进程内共享一个客户端（内部是连接池）。

    连接池绑定创建它的事件循环。pytest 每个用例一个新循环，所以循环变了就重建；
    生产进程只有一个循环，等价于普通的单例。
    """
    global _client, _loop
    loop = asyncio.get_running_loop()
    if _client is None or _loop is not loop:
        _client = Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
            retry=Retry(NoBackoff(), 0),
        )
        _loop = loop
    return _client


async def close_redis() -> None:
    global _client, _loop
    if _client is not None:
        await _client.aclose()
    _client = None
    _loop = None
