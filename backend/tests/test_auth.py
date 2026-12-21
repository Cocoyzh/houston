"""S5-D1 鉴权：注册、登录、JWT、API Key，以及"所有业务接口都要凭证"。全部走真实鉴权（anon_client）。"""

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import select, text

from app.core import security
from app.core.config import settings
from app.main import app
from app.models.api_key import ApiKey
from app.models.task import Task, TaskStatus
from app.models.user import User

PASSWORD = "s3cret-pw!"
TASK = {"title": "t", "prompt": "p"}


@pytest.fixture(autouse=True)
def fast_bcrypt(monkeypatch):
    """成本从 12 降到 4，测试不用每次等 0.2 秒。"""
    real = bcrypt.gensalt
    monkeypatch.setattr(security.bcrypt, "gensalt", lambda: real(4))


async def register(c: AsyncClient, username: str = "alice", password: str = PASSWORD):
    return await c.post("/auth/register", json={"username": username, "password": password})


async def login(c: AsyncClient, username: str = "alice", password: str = PASSWORD):
    return await c.post("/auth/login", json={"username": username, "password": password})


async def jwt_headers(c: AsyncClient, username: str = "alice") -> dict[str, str]:
    assert (await register(c, username)).status_code == 201
    token = (await login(c, username)).json()["access_token"]
    # 登录会留下 Cookie（S6-D1），httpx 之后每个请求都自动带上。清掉它，"不带凭证"的用例才真的是匿名
    c.cookies.clear()
    return {"Authorization": f"Bearer {token}"}


def sign(payload: dict, key: str | None = None, algorithm: str = "HS256") -> dict[str, str]:
    key = settings.jwt_secret.get_secret_value() if key is None else key
    return {"Authorization": f"Bearer {jwt.encode(payload, key, algorithm=algorithm)}"}


# ---------- 默认拒绝 ----------

PUBLIC = {"/health", "/auth/register", "/auth/login", "/auth/logout"}


async def test_every_route_requires_credentials_except_whitelist(anon_client):
    """从 OpenAPI 列出所有接口，逐个不带凭证地请求。以后新加的接口忘了鉴权，这里会失败。"""
    checked = 0
    for path, methods in app.openapi()["paths"].items():
        if path in PUBLIC:
            continue
        url = path.replace("{name}", "patch")
        for param in ("{task_id}", "{key_id}"):
            url = url.replace(param, str(uuid.uuid4()))
        for method in methods:
            # 故意不带请求体：应该先报 401，而不是先告诉匿名用户参数哪里不对
            r = await anon_client.request(method.upper(), url)
            assert r.status_code == 401, f"{method} {path} -> {r.status_code}"
            assert r.headers["WWW-Authenticate"] == "Bearer"
            checked += 1
    assert checked >= 10


# ---------- 注册与登录 ----------


async def test_register_login_then_create_task(anon_client, db_session):
    user_id = (await register(anon_client)).json()["id"]
    r = await login(anon_client)
    assert r.status_code == 200 and r.json()["expires_in"] == settings.jwt_expires_seconds
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    created = await anon_client.post("/tasks", json=TASK, headers=headers)
    assert created.status_code == 201
    # 任务归属来自凭证
    task = await db_session.get(Task, uuid.UUID(created.json()["id"]))
    assert str(task.user_id) == user_id


async def test_user_id_in_body_is_ignored(anon_client, db_session):
    """请求体里自称是别人没有用。"""
    victim = (await register(anon_client, "victim")).json()["id"]
    headers = await jwt_headers(anon_client, "attacker")
    r = await anon_client.post("/tasks", json={**TASK, "user_id": victim}, headers=headers)
    task = await db_session.get(Task, uuid.UUID(r.json()["id"]))
    assert str(task.user_id) != victim


async def test_password_is_stored_only_as_bcrypt_hash(anon_client, db_session):
    await register(anon_client, "alice")
    await register(anon_client, "bob")
    rows = (await db_session.execute(text("SELECT users::text AS raw, password_hash FROM users"))).all()
    assert all(PASSWORD not in r.raw and r.password_hash.startswith("$2b$") for r in rows)
    # 密码相同，哈希不同：每个用户的盐不一样
    assert rows[0].password_hash != rows[1].password_hash


async def test_concurrent_register_same_name_one_wins(anon_client, db_session):
    results = await asyncio.gather(*(register(anon_client) for _ in range(5)))
    assert sorted(r.status_code for r in results) == [201, 409, 409, 409, 409]
    assert len((await db_session.scalars(select(User))).all()) == 1


@pytest.mark.parametrize(
    "username, password",
    [
        ("al", PASSWORD),
        ("Alice", PASSWORD),
        ("a b c", PASSWORD),
        ("alice", "short"),
        ("alice", "密" * 25),  # 25 个字，75 字节，超过 bcrypt 的 72
    ],
)
async def test_register_rejects_invalid_input(anon_client, username, password):
    assert (await register(anon_client, username, password)).status_code == 422


async def test_login_failures_look_identical(anon_client, db_session):
    await register(anon_client)
    db_session.add(User(username="dev", password_hash=None))
    await db_session.commit()
    results = [
        await login(anon_client, password="wrong-password"),
        await login(anon_client, username="nobody"),
        await login(anon_client, username="dev"),  # 没设密码的旧用户
        await login(anon_client, username="dev", password="dummy"),  # 恰好是假哈希对应的密码
        await login(anon_client, password="x" * 100),  # 超过 72 字节，不能变成 500
    ]
    assert {(r.status_code, r.text) for r in results} == {(401, results[0].text)}


async def test_unknown_user_still_runs_bcrypt(anon_client, monkeypatch):
    """响应时间不能暴露用户名是否存在。不测耗时（会抖），测"确实跑了一次 bcrypt"。"""
    calls = []
    real = bcrypt.checkpw
    monkeypatch.setattr(security.bcrypt, "checkpw", lambda *a: calls.append(1) or real(*a))
    await login(anon_client, username="nobody")
    assert len(calls) == 1


async def test_nul_in_input_is_422_not_500(anon_client):
    headers = await jwt_headers(anon_client)
    assert (await login(anon_client, username="a\x00b")).status_code == 422
    r = await anon_client.post("/auth/api-keys", json={"name": "a\x00"}, headers=headers)
    assert r.status_code == 422


async def test_bcrypt_does_not_block_event_loop(monkeypatch):
    """算 bcrypt 时别的协程要能继续跑。用会睡 0.3 秒的假 checkpw，去掉机器快慢的影响。"""
    monkeypatch.setattr(security.bcrypt, "checkpw", lambda *a: time.sleep(0.3) or True)
    verifying = asyncio.create_task(security.verify_password("x", "hash"))
    ticks = 0
    while not verifying.done():
        await asyncio.sleep(0.01)
        ticks += 1
    assert ticks > 5


# ---------- JWT ----------


async def test_jwt_rejects_every_bad_token(anon_client):
    user_id = (await register(anon_client)).json()["id"]
    now = datetime.now(UTC)
    exp = now + timedelta(hours=1)
    good = {"sub": user_id, "exp": exp, "iat": now}
    assert (await anon_client.get("/tasks", headers=sign(good))).status_code == 200

    header, _, signature = sign(good)["Authorization"].split(".")
    forged_payload = sign({"sub": str(uuid.uuid4()), "exp": exp, "iat": now})["Authorization"].split(".")[1]
    bad = {
        "改了 payload、沿用旧签名": {"Authorization": f"{header}.{forged_payload}.{signature}"},
        "别的密钥签的": sign(good, key="another-secret-0123456789abcdefghij"),
        "alg=none": sign(good, key="", algorithm="none"),
        "过期": sign({"sub": user_id, "exp": now - timedelta(seconds=1), "iat": now - timedelta(hours=1)}),
        "没有 exp": sign({"sub": user_id, "iat": now}),
        "没有 sub": sign({"exp": exp, "iat": now}),
        "没有 iat": sign({"sub": user_id, "exp": exp}),   # P0.5：改密码靠 iat 作废旧 JWT，没有它就判断不了
        "iat 不是数字": sign({"sub": user_id, "exp": exp, "iat": "yesterday"}),
        "sub 不是 UUID": sign({"sub": "alice", "exp": exp, "iat": now}),
        "用户不存在": sign({"sub": str(uuid.uuid4()), "exp": exp, "iat": now}),
        "不是 JWT": {"Authorization": "Bearer garbage"},
        "不是 Bearer": {"Authorization": "Basic YTpi"},
    }
    for name, headers in bad.items():
        assert (await anon_client.get("/tasks", headers=headers)).status_code == 401, name


# ---------- API Key ----------


async def create_key(c: AsyncClient, headers: dict[str, str], name: str = "ci") -> dict:
    r = await c.post("/auth/api-keys", json={"name": name}, headers=headers)
    assert r.status_code == 201 and r.headers["Cache-Control"] == "no-store"
    return r.json()


async def test_api_key_lifecycle(anon_client, db_session):
    headers = await jwt_headers(anon_client)
    old, new = await create_key(anon_client, headers, "old"), await create_key(anon_client, headers, "new")

    created = await anon_client.post("/tasks", json=TASK, headers={"X-API-Key": old["key"]})
    assert created.status_code == 201
    # 两种凭证是同一个用户：用 Key 建的任务，JWT 能看到
    listed = (await anon_client.get("/tasks", headers=headers)).json()["items"]
    assert [t["id"] for t in listed] == [created.json()["id"]]

    # 完整的 Key 只在创建时出现，列表和数据库里都没有
    r = await anon_client.get("/auth/api-keys", headers=headers)
    assert {k["name"] for k in r.json()} == {"old", "new"}
    dump = " ".join(await db_session.scalars(text("SELECT api_keys::text FROM api_keys")))
    for k in (old, new):
        assert k["key"] not in r.text and k["key"] not in dump

    # 作废立即生效、可重复，且不影响另一把
    for _ in range(2):
        assert (await anon_client.delete(f"/auth/api-keys/{old['id']}", headers=headers)).status_code == 204
    assert (await anon_client.get("/tasks", headers={"X-API-Key": old["key"]})).status_code == 401
    assert (await anon_client.get("/tasks", headers={"X-API-Key": new["key"]})).status_code == 200


async def test_wrong_api_key_is_401(anon_client):
    headers = await jwt_headers(anon_client)
    key = await create_key(anon_client, headers)
    # 拿库里的哈希或前缀当 Key 用，都不行：这正是"只存哈希"的意义
    for bad in ("", "hou_wrong", key["prefix"], security.hash_api_key(key["key"])):
        assert (await anon_client.get("/tasks", headers={"X-API-Key": bad})).status_code == 401


async def test_bad_jwt_does_not_fall_back_to_api_key(anon_client):
    key = await create_key(anon_client, await jwt_headers(anon_client))
    both = {"Authorization": "Bearer garbage", "X-API-Key": key["key"]}
    assert (await anon_client.get("/tasks", headers=both)).status_code == 401


async def test_api_key_cannot_manage_api_keys(anon_client):
    """偷到一把 Key 的人不能给自己再造一把。"""
    key = await create_key(anon_client, await jwt_headers(anon_client))
    h = {"X-API-Key": key["key"]}
    assert (await anon_client.post("/auth/api-keys", json={"name": "x"}, headers=h)).status_code == 401
    assert (await anon_client.delete(f"/auth/api-keys/{key['id']}", headers=h)).status_code == 401


async def test_cannot_see_or_revoke_others_key(anon_client, db_session):
    key = await create_key(anon_client, await jwt_headers(anon_client, "alice"))
    bob = await jwt_headers(anon_client, "bob")
    assert (await anon_client.get("/auth/api-keys", headers=bob)).json() == []
    assert (await anon_client.delete(f"/auth/api-keys/{key['id']}", headers=bob)).status_code == 404
    assert (await db_session.get(ApiKey, uuid.UUID(key["id"]))).revoked_at is None


# ---------- 鉴权不能在请求期间占着连接 ----------


async def test_auth_releases_connection_before_handler_runs(anon_client, engine, db_session, monkeypatch):
    """SSE 会推流几分钟。鉴权查库用的连接必须先还回去，不能跟着整个响应一起占着。"""
    headers = await jwt_headers(anon_client)
    user = await db_session.scalar(select(User))
    task = Task(title="t", prompt="p", user_id=user.id, status=TaskStatus.RUNNING, attempt=1)
    db_session.add(task)
    await db_session.commit()
    await db_session.close()

    in_use = []

    async def fake_stream(*_):
        in_use.append(engine.pool.checkedout())
        yield ": ping\n\n"

    monkeypatch.setattr("app.api.events._event_stream", fake_stream)
    assert (await anon_client.get(f"/tasks/{task.id}/events", headers=headers)).status_code == 200
    assert in_use == [0]


# ---------- Cookie 登录（S6-D1） ----------


async def test_login_cookie_attributes(anon_client, monkeypatch):
    """HttpOnly 防页面脚本读取，SameSite=Strict 防 CSRF；Secure 由配置决定。"""
    await register(anon_client)
    header = (await login(anon_client)).headers["set-cookie"].lower()
    assert "httponly" in header and "samesite=strict" in header and "path=/" in header
    assert f"max-age={settings.jwt_expires_seconds}" in header
    assert "secure" not in header
    monkeypatch.setattr(settings, "session_cookie_secure", True)
    assert "; secure" in (await login(anon_client)).headers["set-cookie"].lower()


async def test_cookie_alone_authenticates_including_sse(anon_client, db_session):
    """浏览器的 EventSource 只能带 Cookie：不给任何请求头，事件流也要能打开；登出之后不行。"""
    user_id = (await register(anon_client)).json()["id"]
    await login(anon_client)  # httpx 和浏览器一样，自己存下 Set-Cookie
    assert (await anon_client.get("/auth/me")).json() == {"id": user_id, "username": "alice"}
    task = Task(user_id=uuid.UUID(user_id), title="t", prompt="p", status=TaskStatus.SUCCEEDED)
    db_session.add(task)
    await db_session.commit()
    assert (await anon_client.get(f"/tasks/{task.id}/events")).status_code == 204  # 已结束、没有事件
    assert (await anon_client.post("/auth/api-keys", json={"name": "k"})).status_code == 201

    assert (await anon_client.post("/auth/logout")).status_code == 204
    assert (await anon_client.get("/auth/me")).status_code == 401
    assert (await anon_client.get(f"/tasks/{task.id}/events")).status_code == 401


async def test_explicit_header_wins_over_cookie(anon_client):
    """请求头无效就是 401，不能悄悄用 Cookie 的身份放行。"""
    bob = await jwt_headers(anon_client, "bob")
    await register(anon_client)
    await login(anon_client)  # 现在 Cookie 是 alice
    assert (await anon_client.get("/auth/me", headers=bob)).json()["username"] == "bob"
    assert (await anon_client.get("/auth/me", headers={"Authorization": "Bearer x"})).status_code == 401
    assert (await anon_client.get("/auth/me", headers={"X-API-Key": "hou_x"})).status_code == 401


async def test_tampered_cookie_is_401(anon_client):
    anon_client.cookies.set("houston_session", "not-a-jwt")
    assert (await anon_client.get("/auth/me")).status_code == 401
