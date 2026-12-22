import logging
import time
import uuid
from collections.abc import Awaitable, Callable

from fastapi import Request, Response

from app.core.logging import is_healthy_probe, request_id_var

logger = logging.getLogger("app.middleware")


async def request_context_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    # 1. 【进门发牌】优先读客户端传来的 X-Request-ID（方便全链路透传），没有就生成一个
    rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex
    token = request_id_var.set(rid)
    start = time.perf_counter()

    status_code = 500
    try:
        # 2. 【放行进楼】交给后面的路由函数（如 create_task）去处理
        response = await call_next(request)
        status_code = response.status_code
        # 3. 【贴回响应头】让前端/调用方也能在响应 Header 里拿到这个 ID
        response.headers["X-Request-ID"] = rid
        return response
    finally:
        # 4. 【出门打卡】计算耗时并打印访问日志
        # ⚠️ 注意：必须在 reset(token) 之前打日志，否则这行日志自己的 req_id 会变回 "-"！
        elapsed_ms = (time.perf_counter() - start) * 1000
        if not is_healthy_probe(request.url.path, status_code):
            logger.info(
                "%s %s -> %s (%.1fms)",
                request.method,
                request.url.path,
                status_code,
                elapsed_ms,
            )
        # 5. 【回收工牌】无论正常返回还是抛异常，都还原上下文变量
        request_id_var.reset(token)