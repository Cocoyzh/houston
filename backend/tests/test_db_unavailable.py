"""数据库连不上时 API 返回 503，而不是 500（S5-D3，补 S5-D1 的缺口）。

① 端口没人监听（PG 停了）：要登录的接口、登录、注册、SSE 都是 503，带 Retry-After，不泄露地址
② PG 正在启动或连接数满了：asyncpg 抛的是另一类异常，同样 503
③ 连接池里的连接被杀掉：这一次 503，下一次恢复正常
④ 反例：SQL 写错、配置里密码不对、读文件出错，仍然是 500，不能把 bug 伪装成"稍后重试"
"""

import asyncio
import struct
import uuid
from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.security import create_access_token
from app.db.session import get_session, get_sessionmaker
from app.main import app

DEAD_URL = "postgresql+asyncpg://u:p@127.0.0.1:1/x"  # 1 号端口没人监听


@asynccontextmanager
async def api_with_db(url: str):
    """把整个 API 的数据库换成 url。raise_app_exceptions=False：未处理的异常变成 500 响应，和真实部署一样。"""
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def override_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[get_sessionmaker] = lambda: factory
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, engine
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@asynccontextmanager
async def pg_that_refuses(sqlstate: str, message: str):
    """一个假的 PG：收到连接请求就回一条带 sqlstate 的 FATAL，然后断开。"""

    async def handle(reader, writer):
        (size,) = struct.unpack("!I", await reader.readexactly(4))
        await reader.readexactly(size - 4)
        if size == 8:  # 客户端先问"支不支持 SSL"，回 N，它会接着发真正的启动包
            writer.write(b"N")
            (size,) = struct.unpack("!I", await reader.readexactly(4))
            await reader.readexactly(size - 4)
        body = f"SFATAL\0VFATAL\0C{sqlstate}\0M{message}\0\0".encode()
        writer.write(b"E" + struct.pack("!I", len(body) + 4) + body)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield f"postgresql+asyncpg://u:p@127.0.0.1:{server.sockets[0].getsockname()[1]}/x"
    finally:
        server.close()


def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(uuid.uuid4())}"}


def assert_unavailable(response) -> None:
    assert response.status_code == 503
    assert int(response.headers["Retry-After"]) > 0
    assert response.json() == {"detail": "Database unavailable, retry later"}


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/tasks", {"prompt": "x"}),
        ("GET", "/tasks", None),
        ("GET", f"/tasks/{uuid.uuid4()}/events", None),
        ("POST", "/auth/login", {"username": "alice", "password": "password123"}),
        ("POST", "/auth/register", {"username": "alice", "password": "password123"}),
    ],
)
async def test_503_when_database_is_down(method, path, body):
    async with api_with_db(DEAD_URL) as (client, _):
        assert_unavailable(await client.request(method, path, json=body, headers=auth()))


@pytest.mark.parametrize(
    ("sqlstate", "message"),
    [("57P03", "the database system is starting up"), ("53300", "sorry, too many clients already")],
)
async def test_503_when_database_refuses_connections(sqlstate, message):
    async with pg_that_refuses(sqlstate, message) as url, api_with_db(url) as (client, _):
        assert_unavailable(await client.get("/tasks", headers=auth()))


async def test_503_once_when_pooled_connection_was_killed(engine):
    async with api_with_db(settings.test_database_url) as (client, api_engine):
        async with api_engine.connect() as conn:
            pid = await conn.scalar(text("SELECT pg_backend_pid()"))
        async with engine.connect() as admin:
            await admin.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        await asyncio.sleep(0.1)
        assert_unavailable(await client.get("/tasks", headers=auth()))
        # 断掉的连接已被连接池丢弃，重试就能好。401：这个 JWT 里的用户不存在，说明库已经查到了
        assert (await client.get("/tasks", headers=auth())).status_code == 401


async def test_wrong_database_password_is_still_500():
    async with (
        pg_that_refuses("28P01", "password authentication failed") as url,
        api_with_db(url) as (client, _),
    ):
        assert (await client.get("/tasks", headers=auth())).status_code == 500


@pytest.mark.parametrize("failure", ["sql", "file"])
async def test_bugs_are_still_500(failure):
    async with api_with_db(settings.test_database_url) as (client, _):
        factory = app.dependency_overrides[get_sessionmaker]()

        async def broken():
            if failure == "file":
                raise PermissionError("cannot read artifact")  # 也是 OSError，但和数据库无关
            async with factory() as session:
                await session.execute(text("SELEC 1"))

        app.dependency_overrides[get_sessionmaker] = broken
        assert (await client.get("/tasks", headers=auth())).status_code == 500
