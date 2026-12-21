"""接口限流（S5-D3）：把 services/rate_limit.py 的判断结果变成 HTTP 429。

按什么计数，比用哪种算法更重要：
- 提交任务：用户 ID；
- 登录：IP + 用户名。只按用户名的话，别人故意输错几次你的密码，就能把你锁在门外；
- 注册：IP。用户名每次都能换，按它计数没有意义。
登录和注册也要限，是因为它们不需要凭证，而每次都要算一次约 0.24 秒的 bcrypt。

已知限制：
- IP 取的是 request.client。前面有反向代理时，直连的对端是代理，所有人会共用一份额度。全栈部署（S6-D1）里由
  nginx 把 X-Forwarded-For 覆盖成它看到的对端 IP，uvicorn 用 --proxy-headers 换进 request.client。
  前提是客户端只能经过 nginx 到达 api（api 不发布端口）：能直连的话，这个头可以随便伪造，限流就绕过去了；
- 攻击者不断换用户名，登录的计数每次都从头开始，挡不住。
"""

import logging
import math
import uuid

from fastapi import HTTPException, Request, status

from app.core.config import settings
from app.services import rate_limit

logger = logging.getLogger(__name__)


async def _enforce(scope: str, who: str, limit: int) -> None:
    wait_ms = await rate_limit.hit(f"{scope}:{who}", limit)
    if wait_ms > 0:
        logger.info("rate limited: scope=%s wait_ms=%s", scope, wait_ms)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests, retry later",
            # 单位是秒，只能是整数。向上取整：向下取整的话，客户端按时来了还是会被拒绝
            headers={"Retry-After": str(math.ceil(wait_ms / 1000))},
        )


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


async def limit_submit(user_id: uuid.UUID) -> None:
    await _enforce("submit", str(user_id), settings.submit_limit_per_minute)


async def limit_login(request: Request, username: str) -> None:
    await _enforce("login", f"{_client_ip(request)}:{username}", settings.login_limit_per_minute)


async def limit_register(request: Request) -> None:
    await _enforce("register", _client_ip(request), settings.register_limit_per_minute)
