"""简版 request-id 结构化日志配置。

核心机制：
1. 使用 contextvars.ContextVar 在当前异步调用链（协程上下文）中保存 request_id；
2. 通过自定义 logging.Filter，在每条日志输出前自动从 ContextVar 取出 request_id 注入 LogRecord；
3. 业务代码直接调用标准 logger.info(...) 即可自动携带 [req_id=...]，无需手动传参。
"""

import contextvars
import logging
import sys

# 1. 定义协程安全的上下文变量
# 默认值设为 "-"：当日志发生在非 HTTP 请求上下文（如服务启动、后台定时任务）时，
# 一眼就能看出这不是某次具体接口请求，避免生成固定随机值造成排查混淆。
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default="-"
)


class RequestIdFilter(logging.Filter):
    """日志过滤器：这里的 filter 不是为了“拦截丢弃”日志，
    而是借用它在每条日志打印前，把当前协程的 request_id 塞进 record 属性里。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


def is_healthy_probe(path: str, status: int) -> bool:
    """成功的健康检查不记日志：它们会把有用的日志挤出保留范围。失败的照常记，那正是要看的。"""
    return path == "/health" and status == 200


class HealthProbeFilter(logging.Filter):
    """丢掉 uvicorn 访问日志里成功的健康检查。"""

    def filter(self, record: logging.LogRecord) -> bool:
        # uvicorn.access 的参数：(客户端地址, 方法, 路径, HTTP 版本, 状态码)。格式变了就放行，不能丢日志
        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return True
        return not is_healthy_probe(args[2], args[4])


def setup_logging(level: str = "INFO") -> None:
    """初始化全局日志格式，挂载 RequestIdFilter。"""
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(RequestIdFilter())

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-5s | [req_id=%(request_id)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(level.upper())
    root_logger.addHandler(handler)

    # uvicorn 先配好自己的日志再导入应用，所以这里加的 filter 不会被它覆盖
    logging.getLogger("uvicorn.access").addFilter(HealthProbeFilter())
