"""pytest 异步测试基建与全局夹具（Fixtures）。

三大核心设计：
1. 独立测试库（agentrunner_test）：与开发库物理隔离，测试随便清空不会冲掉 seed 数据。
2. TRUNCATE 表级隔离（而非事务回滚）：W2 的并发认领竞态需要多个连接真实 commit，
   用每个测试前 TRUNCATE 才能还原最真实的生产事务行为。
3. dependency_overrides 替换 get_session：不改动任何业务代码，把 API 路由的数据库会话切到测试库。
"""

import os
import uuid
from collections.abc import AsyncGenerator

# 必须在 import app 之前：Settings 在导入时就读取配置。用固定的假密钥，测试不依赖本机 .env 里的真密钥
os.environ["JWT_SECRET"] = "test-only-jwt-secret-0123456789abcdef"
os.environ["LLM_KEY_SECRET"] = "0123456789abcdef" * 4

import pytest
from fastapi import Depends
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

import app.models  # noqa: F401 确保四张表注册到 Base.metadata
from app.api.deps import get_current_user
from app.core.config import settings
from app.core.redis import close_redis
from app.db.base import Base
from app.db.session import get_session, get_sessionmaker
from app.main import app
from app.models.user import User

# 追踪（S5-D4）：整个测试进程装一个 provider（OTel 全局只能装一次，后装的会被忽略）。
# Simple 而不是 Batch：span 结束的那一刻就同步进了内存列表，测试紧接着断言就能拿到，不用等 5 秒一批
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

SPAN_EXPORTER = InMemorySpanExporter()
_test_provider = TracerProvider()
_test_provider.add_span_processor(SimpleSpanProcessor(SPAN_EXPORTER))
trace.set_tracer_provider(_test_provider)

_schema_ready = False


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    """为每个测试创建独立的异步 Engine（绑定当前测试的事件循环），并在建连后确保表结构存在。

    每次运行 pytest 时先重建一次整个 schema：create_all 只建不存在的表，不会给已有的表加列，
    模型改了之后测试库会一直停在旧结构（S5-D1 给 users 加列时碰到）。
    """
    global _schema_ready
    eng = create_async_engine(settings.test_database_url, pool_pre_ping=True)
    if not _schema_ready:
        assert eng.url.database.endswith("_test"), f"拒绝清空非测试库：{eng.url.database}"
        async with eng.begin() as conn:
            await conn.exec_driver_sql("DROP SCHEMA public CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA public")
            await conn.run_sync(Base.metadata.create_all)
        _schema_ready = True
    yield eng
    await eng.dispose()


@pytest.fixture(autouse=True)
async def clean_db(engine: AsyncEngine) -> AsyncGenerator[None, None]:
    """每个测试运行前自动清空所有业务表（autouse=True），保证测试之间互不污染。"""
    async with engine.begin() as conn:
        await conn.exec_driver_sql(
            "TRUNCATE task_events, usage_records, model_prices, tasks, users RESTART IDENTITY CASCADE"
        )
    yield


@pytest.fixture(autouse=True)
async def redis_client() -> AsyncGenerator[None, None]:
    """Redis 客户端的连接池绑定事件循环，每个用例结束时关掉，下一个用例在新循环里重建（S3-D5）。"""
    yield
    await close_redis()


@pytest.fixture(autouse=True)
def rate_limit_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """限流照常生效，但每个用例用自己的 key 前缀，计数互不影响（S5-D3）。

    不清空 Redis：测试和开发共用同一个实例。留下的 key 最多一分钟就自己过期。
    """
    monkeypatch.setattr(settings, "rate_limit_prefix", f"rl-test-{uuid.uuid4().hex}")


@pytest.fixture
async def db_session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    """提供直接操作测试库的会话（供测试预置特定状态的数据，例如直接造一条 running 状态的任务）。"""
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session


@pytest.fixture
async def anon_client(engine: AsyncEngine) -> AsyncGenerator[AsyncClient, None]:
    """内存级异步 HTTP 客户端，数据库切到测试库，鉴权走真实流程（S5-D1）。不带凭证就是 401。"""
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def override_get_session() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    # SSE 接口和鉴权依赖拿的是工厂（自己开短 session），也要切到测试库
    app.dependency_overrides[get_sessionmaker] = lambda: session_factory
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def client(anon_client: AsyncClient) -> AsyncClient:
    """已登录为 dev 用户的客户端：跳过鉴权，给不关心鉴权的业务测试用。真实鉴权在 test_auth.py。"""

    async def override_current_user(session: AsyncSession = Depends(get_session)) -> User:
        # 用到时才建，且允许已存在：很多测试自己先插了 dev 用户
        await session.execute(
            pg_insert(User).values(id=settings.dev_user_id, username="dev").on_conflict_do_nothing()
        )
        await session.commit()
        return User(id=settings.dev_user_id, username="dev")

    app.dependency_overrides[get_current_user] = override_current_user
    return anon_client


@pytest.fixture
def spans() -> InMemorySpanExporter:
    """本用例产生的 span（S5-D4）。开始前清空，其他用例留下的不会混进来。"""
    SPAN_EXPORTER.clear()
    return SPAN_EXPORTER
