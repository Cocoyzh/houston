"""滑动窗口限流（S5-D3）：任意连续的 window 毫秒里，同一个 key 最多放行 limit 次。

每个 key 在 Redis 里是一个 ZSet，存最近放行过的每一次，score 是放行的时间（毫秒）。一次判断分四步：
删掉窗口以外的 → 数剩下几条 → 判断 → 放行就记一条。

为什么写成一个 Lua 脚本：拆成几条命令的话，两个请求可能都在对方记账之前数了数，都数到 limit-1，
都放行，和 S1 的朴素认领是同一类竞态。实测上限 10、同时 50 个请求：拆开放行了 38~50 个，
Lua 恰好 10 个（2026-12-14，Redis 7.4）。脚本执行期间 Redis 不处理别的命令，所以脚本必须短。

为什么不用固定窗口：在整分交界处，两秒内能放行两倍。代价是每个 key 要存最多 limit 条，上限小才划算。
"""

import logging
import uuid

from redis.exceptions import RedisError

from app.core.config import settings
from app.core.redis import get_redis

logger = logging.getLogger(__name__)

# KEYS[1] 计数用的 key；ARGV: 窗口毫秒数、上限、这一次的唯一标识。返回还要等多少毫秒，0 表示放行。
# 时间用 Redis 的 TIME，不用 API 进程的：多个 API 副本的时钟有偏差，要由同一个时钟裁决（同租约用数据库的 now()）
_SLIDING_WINDOW = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])

redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
local count = redis.call('ZCARD', KEYS[1])
if count >= limit then
  -- 等到剩下 limit-1 条时才有空位，也就是第 count-limit+1 旧的那条过期（下标从 0 开始）。
  -- 平时 count 等于 limit，就是最旧的那条；上限刚被调小时 count 会更大
  local entry = redis.call('ZRANGE', KEYS[1], count - limit, count - limit, 'WITHSCORES')
  return tonumber(entry[2]) + window - now
end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('PEXPIRE', KEYS[1], window)
return 0
"""


async def hit(key: str, limit: int, window_ms: int = 60_000) -> int:
    """尝试用掉一次额度。返回 0 表示放行，大于 0 表示被限流、还要等多少毫秒。

    被拒绝的不记账：否则用户越是重试，被挡得越久。

    Redis 出错时放行（fail-open）：限流是保护措施，不能因为它坏了，就让整个提交功能不可用。
    Redis 连得上但不回话时，每个请求最多多等 1 秒（core/redis.py 的 socket_timeout）。
    """
    try:
        return await get_redis().eval(
            _SLIDING_WINDOW,
            1,
            f"{settings.rate_limit_prefix}:{key}",
            window_ms,
            limit,
            # 成员必须唯一：同一毫秒里的两次请求如果成员相同，ZSet 只会留一条，就少数了一次
            uuid.uuid4().hex,
        )
    except (RedisError, OSError) as e:
        logger.warning("rate limiter unavailable, allowing: %s: %s", type(e).__name__, e)
        return 0
