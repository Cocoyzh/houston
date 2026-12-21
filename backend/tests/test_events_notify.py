"""S3-D5：Redis 通知唤醒 SSE 读者。

三个验收点：
  1. 通知能叫醒读者：兜底超时调到 10 秒，事件仍然在零点几秒内推出去（量出来的延迟会打印出来）；
  2. 竞态窗口不漏：读者"补查完、还没开始等"的时候提交的事件，靠先订阅攒下的通知照样能拿到；
  3. Redis 挂了只是变慢：连不上 / 订阅连接中途被断，都退化成轮询，事件一条不少。

前两个用例直接迭代 _event_stream 生成器，能拿到每条消息真实的到达时刻
（走 httpx ASGITransport 要等整个响应结束才返回，量不出延迟）。
"""

import asyncio
import json
import logging
import time
import uuid

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.api import events as events_api
from app.core.config import settings
from app.core.redis import close_redis, get_redis
from app.models.task import Task, TaskStatus
from app.models.user import User
from app.services.events import append_event
from app.services.notify import notify_task

SLOW_FALLBACK = 10.0  # 比用例的超时长得多：用例能按时结束，只可能是通知叫醒的


@pytest.fixture
def factory(engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def redis_up() -> None:
    try:
        await get_redis().ping()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"需要 Redis（docker compose up -d redis）：{e}")


async def _seed_running(factory) -> uuid.UUID:
    async with factory() as s:
        await s.merge(User(id=settings.dev_user_id, username="dev"))
        await s.flush()
        task = Task(
            title="notify", prompt="p", user_id=settings.dev_user_id,
            status=TaskStatus.RUNNING, attempt=1,
        )
        s.add(task)
        await s.commit()
        return task.id


async def _append(factory, task_id: uuid.UUID, type_: str = "log") -> None:
    async with factory() as s:
        await append_event(s, task_id, attempt=1, type=type_, message=type_)
        await s.commit()
    await notify_task(task_id)


async def _finish(factory, task_id: uuid.UUID) -> None:
    async with factory() as s:
        await s.execute(update(Task).where(Task.id == task_id).values(status=TaskStatus.SUCCEEDED))
        await append_event(s, task_id, attempt=1, type="done", message="final")
        await s.commit()
    await notify_task(task_id)


def _seq(chunk: str) -> int:
    data = next(line for line in chunk.split("\n") if line.startswith("data: "))
    return json.loads(data[len("data: "):])["seq"]


async def test_notification_wakes_reader_before_fallback(factory, redis_up, monkeypatch) -> None:
    monkeypatch.setattr(settings, "sse_notify_timeout", SLOW_FALLBACK)
    task_id = await _seed_running(factory)
    gen = events_api._event_stream(factory, task_id, 0)
    try:
        assert (await anext(gen)).startswith("retry:")
        nxt = asyncio.create_task(anext(gen))  # 订阅 → 补查（空）→ 开始等通知
        await asyncio.sleep(0.3)
        assert not nxt.done()

        t0 = time.monotonic()
        await _append(factory, task_id)
        chunk = await asyncio.wait_for(nxt, 2)
        latency = time.monotonic() - t0
        print(f"\ncommit+publish → 读者推出这条事件：{latency * 1000:.1f} ms")

        assert _seq(chunk) == 1
        assert latency < 0.5  # 旧实现的最坏值就是 sse_poll_interval=0.5
    finally:
        await gen.aclose()


async def test_event_committed_right_after_backfill_is_not_missed(
    factory, redis_up, monkeypatch
) -> None:
    """竞态窗口：读者补查拿到空结果、还没开始等，这时 worker 提交并发通知。

    读者已经订阅，通知被攒在订阅连接里，读者一开始等就立刻醒来。
    如果顺序反过来（先查后订），这条通知没人收，只能等 10 秒兜底，wait_for(…, 2) 会超时。
    """
    monkeypatch.setattr(settings, "sse_notify_timeout", SLOW_FALLBACK)
    task_id = await _seed_running(factory)
    real_poll = events_api._poll_once
    injected = False

    async def poll_then_commit_in_the_gap(session, tid, cursor):
        nonlocal injected
        result = await real_poll(session, tid, cursor)
        if not injected:
            injected = True
            assert result[1] == []  # 补查确实没看到它：它是在查询之后才提交的
            await _append(factory, task_id)
            await _finish(factory, task_id)
        return result

    monkeypatch.setattr(events_api, "_poll_once", poll_then_commit_in_the_gap)

    async def collect() -> list[str]:
        return [c async for c in events_api._event_stream(factory, task_id, 0)]

    chunks = await asyncio.wait_for(collect(), 2)
    assert [_seq(c) for c in chunks if c.startswith("id:")] == [1, 2]


async def test_redis_unreachable_falls_back_to_polling(client, factory, monkeypatch, caplog) -> None:
    monkeypatch.setattr(settings, "redis_url", "redis://localhost:1/0")  # 没人监听的端口
    monkeypatch.setattr(settings, "sse_notify_timeout", SLOW_FALLBACK)
    monkeypatch.setattr(settings, "sse_poll_interval", 0.05)
    await close_redis()  # 丢掉可能已经按旧地址建好的客户端
    task_id = await _seed_running(factory)

    with caplog.at_level(logging.WARNING):
        stream = asyncio.create_task(client.get(f"/tasks/{task_id}/events"))
        await asyncio.sleep(0.2)
        t0 = time.monotonic()
        await _append(factory, task_id)  # notify 失败只记日志，不能抛
        await _append(factory, task_id)
        await _finish(factory, task_id)
        r = await asyncio.wait_for(stream, 2)
        elapsed = time.monotonic() - t0

    assert [int(m.split("\n")[0][4:]) for m in r.text.split("\n\n") if m.startswith("id:")] == [1, 2, 3]
    assert "fallback to polling" in caplog.text
    assert "notify failed" in caplog.text
    # 三次 notify 失败都是 connection refused，立刻返回；redis-py 默认的重试退避会让这里慢好几秒
    assert elapsed < 1.0


async def test_subscription_lost_midstream_falls_back_to_polling(
    factory, redis_up, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(settings, "sse_notify_timeout", SLOW_FALLBACK)
    monkeypatch.setattr(settings, "sse_poll_interval", 0.05)
    task_id = await _seed_running(factory)
    gen = events_api._event_stream(factory, task_id, 0)
    try:
        await anext(gen)
        nxt = asyncio.create_task(anext(gen))
        await asyncio.sleep(0.3)  # 读者已订阅、正在等

        with caplog.at_level(logging.WARNING):
            # 模拟 Redis 重启：服务端断开所有订阅连接
            await get_redis().client_kill_filter(_type="pubsub")
            await asyncio.sleep(0.2)
            async with factory() as s:  # 只写库、不发通知：拿到它只能靠轮询
                await append_event(s, task_id, attempt=1, type="log", message="no bell")
                await s.commit()
            chunk = await asyncio.wait_for(nxt, 2)

        assert _seq(chunk) == 1
        assert "subscription lost" in caplog.text
    finally:
        await gen.aclose()
