"""数据库连不上时，统一返回 503 + Retry-After（S5-D3）。

在这之前是 500。500 的意思是"程序有 bug"，503 是"服务暂时不可用，稍后重试"。更不能是 401：
鉴权要查库，库挂了只说明现在没法确认你是谁，不说明凭证无效，返回 401 会让客户端把用户登出。
请求仍然是被拒绝的（fail-closed）：异常在鉴权里抛出，业务代码没有执行。

只认"连不上"这一类，实测 asyncpg 有三种表现（tests/test_db_unavailable.py）：
  - 建连被拒、被重置、超时、域名解析失败：Python 内置的异常，SQLAlchemy 不包装；
  - PG 正在启动或关闭（57P03）、连接数满了（53300）：asyncpg 自己的异常，SQLAlchemy 也不包装；
  - 用着用着断了：DBAPIError，并且 connection_invalidated=True。
其他的仍是 500：SQL 写错、约束冲突、密码配置错，重试多少次都一样，伪装成 503 只会把 bug 藏起来。
不登记整个 OSError：读文件失败（PermissionError 等）也是 OSError，和数据库无关。

API 里别处的网络错误到不了这里：Redis 和 git 的异常都在各自的模块里处理掉了。
已知限制：
  - 连得上但不回话时，要等 asyncpg 的建连超时（默认 60 秒）才会变成 503；
  - COMMIT 发出去了、没收到回复，也是 503，但可能已经写成功。提交任务的重试要带 Idempotency-Key。
"""

import logging
import socket

from asyncpg.exceptions import CannotConnectNowError, TooManyConnectionsError
from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError

logger = logging.getLogger(__name__)

_UNAVAILABLE = (
    ConnectionError,
    TimeoutError,
    socket.gaierror,
    CannotConnectNowError,
    TooManyConnectionsError,
)


async def _unavailable(request: Request, exc: Exception) -> JSONResponse:
    # 细节只进日志：异常信息里有数据库的地址和端口
    logger.error("database unavailable: %s: %s", type(exc).__name__, exc)
    return JSONResponse(
        {"detail": "Database unavailable, retry later"},
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        headers={"Retry-After": "5"},
    )


async def _dbapi_error(request: Request, exc: DBAPIError) -> JSONResponse:
    if exc.connection_invalidated:
        return await _unavailable(request, exc)
    raise exc  # 不是连接问题：继续往外抛，照常变成 500 并打出 traceback


def install_error_handlers(app: FastAPI) -> None:
    for exc_type in _UNAVAILABLE:
        app.add_exception_handler(exc_type, _unavailable)
    app.add_exception_handler(DBAPIError, _dbapi_error)
