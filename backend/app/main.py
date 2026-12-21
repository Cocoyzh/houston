from fastapi import Depends, FastAPI
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from starlette.middleware.base import BaseHTTPMiddleware

from app.api import auth, events, llm, repos, tasks, usage
from app.api.deps import get_current_user
from app.api.errors import install_error_handlers
from app.core.logging import setup_logging
from app.core.middleware import request_context_middleware
from app.core.tracing import setup_tracing

# 1. 初始化全局日志格式
setup_logging()
# 追踪（S5-D4）：没配 OTEL_ENDPOINT 时什么都不做
setup_tracing("agentrunner-api")

app = FastAPI(
    title="AgentRunner API",
    description="Agent 任务运行平台",
    version="0.1.0",
)

# 2. 注册请求上下文中间件
app.add_middleware(BaseHTTPMiddleware, dispatch=request_context_middleware)

# 3. 数据库连不上 → 503，而不是 500（S5-D3）
install_error_handlers(app)

# 注册和登录不需要凭证；管理 API Key 的接口自己要求 JWT
app.include_router(auth.router)

# 业务接口默认全部要登录（S5-D1）。挂在这里而不是逐个接口写，新加的接口忘了写也不会裸奔。
# 同一个请求里 FastAPI 会缓存依赖结果，接口再声明 CurrentUser 不会重复鉴权。
# 这只回答"你是谁"。"这个任务是不是你的"要看具体哪个任务，写在各接口自己的查询里（S5-D2）
login_required = [Depends(get_current_user)]
app.include_router(tasks.router, dependencies=login_required)
app.include_router(events.router, dependencies=login_required)
app.include_router(repos.router, dependencies=login_required)
app.include_router(usage.router, dependencies=login_required)
app.include_router(llm.router, dependencies=login_required)


@app.get("/health")
async def health_check():
    return {"status": "ok"}


# 自动埋点（S5-D4）：每个请求一个 SERVER span（POST /tasks 就是任务 trace 的根），
# 请求头里带了 traceparent 就接到调用方的 trace 下面。它改写的是 build_middleware_stack，
# 写在哪一行都会包在整个中间件栈的最外层（含 request_id 中间件），中间件里的耗时也算在 span 里。
# 不要 ASGI 内部的 receive/send 子 span（每个请求多出两三个，没有信息量）；健康检查不记
FastAPIInstrumentor.instrument_app(app, excluded_urls="health", exclude_spans=["receive", "send"])