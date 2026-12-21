"""追踪（S5-D4）：每个任务一条 trace，从 POST /tasks 一直到 worker 写完终态。

跨进程靠任务行本身：API 建任务时把当前 span 的 traceparent 写进 tasks.trace_context（同一条 INSERT），
worker 认领后读出来当 task.execute 的父亲。重派的每个 attempt 读到的是同一个值，所以都挂在同一个 POST 下面。

原则：追踪坏了，业务不能跟着坏。
  - 没配 otel_endpoint 就不安装 provider，下面的函数全部退化成空操作
  - extract 遇到空的、坏的 trace_context 不抛异常，task.execute 退化成一棵新树的根
  - 导出走 BatchSpanProcessor：后台线程发送，队列满了丢弃，不阻塞请求和任务
"""

import re
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from app.core.config import settings

# 模块导入时就能拿：provider 装好之前它是个代理，装好之后自动转给真正的 provider
tracer = trace.get_tracer("houston")

_provider: TracerProvider | None = None  # 只记自己装的那个，shutdown 时不碰别人装的（比如测试的）


def setup_tracing(service_name: str) -> None:
    """进程启动时调用一次。service_name 是 Jaeger 里按进程筛选用的名字。"""
    global _provider
    if settings.otel_endpoint is None or _provider is not None:
        return
    # 只在启用时才导入导出器：没配的进程（测试、脚本）不需要它
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=settings.otel_endpoint)))
    trace.set_tracer_provider(provider)
    _provider = provider


def shutdown_tracing() -> None:
    """把队列里还没发出去的 span 发完。

    正常退出时 SDK 的 atexit 钩子也会做这件事；显式调用是为了让"退出前会发完"写在代码里，
    而不是依赖一个看不见的默认行为。SIGKILL 时什么都救不了。
    """
    if _provider is not None:
        _provider.shutdown()


def current_trace_context() -> dict[str, str] | None:
    """当前 span 的 traceparent，存进 tasks.trace_context。不在任何 span 里时是 None。

    追踪没启用时通常也是 None；但如果请求头带了 traceparent，空操作的 span 会原样带着调用方的上下文，
    这里就会把它存下来（实验验证过）。同理，启用时客户端可以自选 trace_id，见 S5-D4 的已知限制。
    """
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier or None


def context_from(trace_context: Any) -> Context:
    """从 tasks.trace_context 还原父上下文。NULL、格式不对、内容是坏的，一律返回空上下文（= 新树的根）。"""
    if not isinstance(trace_context, dict):
        return Context()
    carrier = {k: v for k, v in trace_context.items() if isinstance(k, str) and isinstance(v, str)}
    # 以空上下文为底，而不是"调用者当前所在的上下文"：父亲只能来自任务行
    return propagate.extract(carrier, context=Context())


_TRACEPARENT = re.compile(r"[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}")


def trace_url(trace_context: Any) -> str | None:
    """这个任务在 Jaeger 里的页面地址；没启用追踪或内容是坏的就是 None。

    traceparent 可能来自客户端的请求头，所以只取格式正确的 trace_id，不把原文拼进链接。
    """
    if settings.trace_ui_url is None or not isinstance(trace_context, dict):
        return None
    m = _TRACEPARENT.fullmatch(str(trace_context.get("traceparent")))
    return f"{settings.trace_ui_url.rstrip('/')}/trace/{m[1]}" if m else None


def tag_task_on_current_span(task_id: Any, *, reused: bool) -> None:
    """给当前 span（POST /tasks）打上 task.id：在 Jaeger 里按任务 ID 搜 trace 靠的就是它。

    reused=True 是幂等重放：这次请求没建任务，返回的是之前那个任务，它的 trace 在第一次提交的请求下面。
    """
    span = trace.get_current_span()
    span.set_attribute("task.id", str(task_id))
    span.set_attribute("task.reused", reused)
