"""S5-D3 限流与每人并发上限。

滑动窗口本身：
  ① 50 个并发、上限 10，恰好放行 10 个（拆成多条命令会多放）
  ② 窗口交界处不能拿到两倍额度（"第一次请求起算、到期清零"的固定窗口会失败）
  ③ 被拒绝的不记账；等够返回的时间就能放行；key 会过期，不会一直留在 Redis 里
  ④ 上限调小之后，返回的等待时间仍然准确
提交接口：
  ⑤ 超限 429 + Retry-After，别的用户不受影响
  ⑥ 重试已经建好的任务（同一个 Idempotency-Key）不被挡
  ⑦ 被限流时不会去调 ls-remote
  ⑧ Redis 拒绝连接、或连得上但不回话，都照常能提交
登录与注册：
  ⑨ 超限后密码正确也是 429，而且不再算 bcrypt；换个用户名、或者换个 IP，不受影响
  ⑩ 注册按 IP 限，换用户名没用
认领时的每人并发上限：
  ⑪ 满额用户的任务被跳过并留在 pending，别人的照常认领；跑完一个就能再领一个
  ⑫ worker 失联占着的名额，回收之后会释放
"""

import asyncio
import contextlib
import time
import uuid
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from sqlalchemy import func, select, update

from app.api import auth as auth_api
from app.api import tasks as tasks_api
from app.core.config import settings
from app.core.redis import get_redis
from app.main import app
from app.models.task import Task, TaskStatus
from app.models.user import User
from app.services import claiming, rate_limit

BODY = {"title": "t", "prompt": "p"}


# ---------- 滑动窗口本身 ----------


async def test_concurrent_hits_allow_exactly_limit():
    waits = await asyncio.gather(*(rate_limit.hit("k", 10) for _ in range(50)))
    assert sum(w == 0 for w in waits) == 10


async def test_no_double_burst_at_window_boundary():
    """上限 3、窗口 1 秒：t=0 用 1 次，t=0.6 再用 2 次。到 t=1.1 只有第一次过期，只能再放行 1 次。"""
    assert await rate_limit.hit("k", 3, 1000) == 0
    await asyncio.sleep(0.6)
    assert [await rate_limit.hit("k", 3, 1000) for _ in range(2)] == [0, 0]
    await asyncio.sleep(0.5)
    waits = [await rate_limit.hit("k", 3, 1000) for _ in range(3)]
    assert sum(w == 0 for w in waits) == 1


async def test_rejected_hits_are_not_counted_and_wait_is_accurate():
    assert [await rate_limit.hit("k", 2, 500) for _ in range(2)] == [0, 0]
    waits = [await rate_limit.hit("k", 2, 500) for _ in range(20)]
    assert all(0 < w <= 500 for w in waits)

    key = f"{settings.rate_limit_prefix}:k"
    assert await get_redis().zcard(key) == 2
    assert 0 < await get_redis().pttl(key) <= 500

    await asyncio.sleep(waits[-1] / 1000 + 0.02)
    assert await rate_limit.hit("k", 2, 500) == 0


async def test_wait_is_accurate_after_limit_is_lowered():
    """已有 3 条时上限从 3 调到 1：要等最新的那条过期，而不是最旧的。"""
    await rate_limit.hit("k", 3, 1000)
    await asyncio.sleep(0.3)
    await rate_limit.hit("k", 3, 1000)
    await rate_limit.hit("k", 3, 1000)
    assert await rate_limit.hit("k", 1, 1000) > 800


# ---------- 提交接口 ----------


async def _login(c, username: str) -> dict[str, str]:
    creds = {"username": username, "password": "s3cret-pw!"}
    assert (await c.post("/auth/register", json=creds)).status_code == 201
    token = (await c.post("/auth/login", json=creds)).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


async def test_submit_limited_per_user(anon_client, monkeypatch):
    monkeypatch.setattr(settings, "submit_limit_per_minute", 3)
    alice, bob = await _login(anon_client, "alice"), await _login(anon_client, "bob")

    codes = [(await anon_client.post("/tasks", json=BODY, headers=alice)).status_code for _ in range(3)]
    assert codes == [201] * 3
    blocked = await anon_client.post("/tasks", json=BODY, headers=alice)
    assert blocked.status_code == 429
    assert 50 <= int(blocked.headers["Retry-After"]) <= 60

    assert (await anon_client.post("/tasks", json=BODY, headers=bob)).status_code == 201


async def test_retry_after_rounds_up(client, monkeypatch):
    async def wait_1200_ms(*args):
        return 1200

    monkeypatch.setattr(rate_limit, "hit", wait_1200_ms)
    blocked = await client.post("/tasks", json=BODY)
    assert (blocked.status_code, blocked.headers["Retry-After"]) == (429, "2")


async def test_idempotent_retry_is_not_limited(client, monkeypatch):
    monkeypatch.setattr(settings, "submit_limit_per_minute", 1)
    headers = {"Idempotency-Key": "k1"}
    first = await client.post("/tasks", json=BODY, headers=headers)
    assert first.status_code == 201
    assert (await client.post("/tasks", json=BODY)).status_code == 429

    retry = await client.post("/tasks", json=BODY, headers=headers)
    assert retry.status_code == 200
    assert retry.json()["id"] == first.json()["id"]


async def test_limited_submit_does_not_resolve_repo(client, monkeypatch):
    calls = 0

    async def fake_resolve(url, ref):
        nonlocal calls
        calls += 1
        return "a" * 40

    monkeypatch.setattr(tasks_api, "resolve_ref", fake_resolve)
    monkeypatch.setattr(settings, "submit_limit_per_minute", 1)
    body = {**BODY, "repo_url": "https://github.com/o/r"}
    codes = [(await client.post("/tasks", json=body)).status_code for _ in range(3)]
    assert codes == [201, 429, 429]
    assert calls == 1


async def test_submit_allowed_when_redis_refuses(client, monkeypatch):
    dead = Redis(port=1, retry=Retry(NoBackoff(), 0))
    monkeypatch.setattr(rate_limit, "get_redis", lambda: dead)
    monkeypatch.setattr(settings, "submit_limit_per_minute", 1)
    codes = [(await client.post("/tasks", json=BODY)).status_code for _ in range(3)]
    assert codes == [201] * 3


async def test_submit_allowed_when_redis_hangs(client, monkeypatch):
    """连得上但永远不回话。用真实的 get_redis()，连同它的 1 秒超时一起验证。"""

    async def silent(reader, writer):
        with contextlib.suppress(ConnectionError):
            await reader.read()  # 一直读到对方断开，从不回复
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(settings, "redis_url", f"redis://127.0.0.1:{port}/0")
    try:
        started = time.monotonic()
        assert (await client.post("/tasks", json=BODY)).status_code == 201
        assert time.monotonic() - started < 3
    finally:
        server.close()


# ---------- 登录与注册 ----------


async def test_login_limited_even_with_correct_password(anon_client, monkeypatch):
    monkeypatch.setattr(settings, "login_limit_per_minute", 2)
    creds = {"username": "victim", "password": "s3cret-pw!"}
    assert (await anon_client.post("/auth/register", json=creds)).status_code == 201

    real, calls = auth_api.verify_password, 0

    async def counting(*args):
        nonlocal calls
        calls += 1
        return await real(*args)

    monkeypatch.setattr(auth_api, "verify_password", counting)
    wrong = {**creds, "password": "wrong"}
    assert [(await anon_client.post("/auth/login", json=wrong)).status_code for _ in range(2)] == [401] * 2

    blocked = await anon_client.post("/auth/login", json=creds)
    assert blocked.status_code == 429 and "Retry-After" in blocked.headers
    assert calls == 2, "被限流的请求不该再算 bcrypt"

    other = {"username": "someone-else", "password": "wrong"}
    assert (await anon_client.post("/auth/login", json=other)).status_code == 401

    # 攻击者用光了额度，账号的主人从自己的 IP 仍然能登录
    transport = ASGITransport(app=app, client=("10.0.0.2", 1234))
    async with AsyncClient(transport=transport, base_url="http://test") as owner:
        assert (await owner.post("/auth/login", json=creds)).status_code == 200


async def test_register_limited_per_ip(anon_client, monkeypatch):
    monkeypatch.setattr(settings, "register_limit_per_minute", 2)
    codes = [
        (await anon_client.post("/auth/register", json={"username": f"user{i}", "password": "s3cret-pw!"})).status_code
        for i in range(3)
    ]
    assert codes == [201, 201, 429]


# ---------- 认领时的每人并发上限 ----------


async def _user(db, name: str) -> uuid.UUID:
    user = User(id=uuid.uuid4(), username=name)
    db.add(user)
    await db.commit()
    return user.id


async def _pending(db, user_id: uuid.UUID, age: int) -> uuid.UUID:
    """age 越大提交得越早，越先被认领。"""
    task = Task(title="t", prompt="p", user_id=user_id, created_at=func.now() - timedelta(seconds=age))
    db.add(task)
    await db.commit()
    return task.id


async def _claim(db) -> uuid.UUID | None:
    task = await claiming.claim(db, "w", strategy="skip_locked")
    return task and task.id


async def test_full_user_is_skipped_until_a_slot_frees(db_session, monkeypatch):
    monkeypatch.setattr(settings, "max_running_per_user", 2)
    alice, bob = await _user(db_session, "alice"), await _user(db_session, "bob")
    a1, a2, a3 = [await _pending(db_session, alice, age) for age in (100, 90, 80)]
    b1 = await _pending(db_session, bob, 10)

    assert [await _claim(db_session) for _ in range(2)] == [a1, a2]
    assert await _claim(db_session) == b1, "Alice 满额，越过她排得更早的 a3"
    assert await _claim(db_session) is None
    status = await db_session.scalar(select(Task.status).where(Task.id == a3))
    assert status == TaskStatus.PENDING

    await db_session.execute(update(Task).where(Task.id == a1).values(status=TaskStatus.SUCCEEDED))
    await db_session.commit()
    assert await _claim(db_session) == a3


async def test_reaped_task_releases_its_slot(db_session, monkeypatch):
    monkeypatch.setattr(settings, "max_running_per_user", 1)
    alice = await _user(db_session, "alice")
    a1 = await _pending(db_session, alice, 100)
    await _pending(db_session, alice, 90)
    assert await _claim(db_session) == a1
    assert await _claim(db_session) is None

    # worker 失联，租约过期
    expired = func.now() - timedelta(seconds=5)
    await db_session.execute(update(Task).where(Task.id == a1).values(lease_expires_at=expired))
    await db_session.commit()
    assert await _claim(db_session) is None, "还没回收，名额仍被占着"
    await claiming.reap_expired(db_session)
    assert await _claim(db_session) == a1
