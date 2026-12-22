"""S3-D1 事件流测试：任务内 seq 的分配语义 + SSE 续传 / 结束 / 心跳 / 不占连接。

seq 部分用两个真实连接制造并发，证明"序号顺序 = 提交顺序"靠的是行锁，而不是运气。
SSE 部分用 httpx 的 ASGITransport：它要等响应结束才返回整个 body，所以每个用例都要让流自己结束
（任务进入终态），否则会一直挂着。
"""

import asyncio
import json
import uuid

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.user import User
from app.services.events import TaskNotFound, append_event
from app.services.notify import notify_task, publish_stream


# ---------- 夹具与工具 ----------


@pytest.fixture
def factory(engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
def fast_sse(monkeypatch: pytest.MonkeyPatch) -> None:
    """把轮询和心跳调快，用例在一两秒内跑完。"""
    monkeypatch.setattr(settings, "sse_poll_interval", 0.05)
    monkeypatch.setattr(settings, "sse_heartbeat_interval", 10.0)


async def _seed_task(factory, status: TaskStatus) -> uuid.UUID:
    async with factory() as s:
        await s.merge(User(id=settings.dev_user_id, username="dev"))
        await s.flush()  # Task 和 User 之间没有 relationship，ORM 不知道要先插 User
        task = Task(title="sse", prompt="p", user_id=settings.dev_user_id, status=status, attempt=1)
        s.add(task)
        await s.commit()
        return task.id


async def _append(factory, task_id: uuid.UUID, *types: str) -> None:
    for t in types:
        async with factory() as s:
            await append_event(s, task_id, attempt=1, type=t, message=f"msg-{t}")
            await s.commit()
        await notify_task(task_id)  # 和真实写者一样：commit 之后发通知（S3-D5）


async def _finish(factory, task_id: uuid.UUID, status: TaskStatus, last_type: str = "done") -> None:
    """模仿 worker 的 terminal.write_result：终态和最后一条事件在同一个事务里提交。"""
    async with factory() as s:
        await s.execute(update(Task).where(Task.id == task_id).values(status=status))
        await append_event(s, task_id, attempt=1, type=last_type, message="final")
        await s.commit()
    await notify_task(task_id)


def _parse(body: str) -> list[dict]:
    """把 SSE 正文拆成消息列表，每条是 {字段: 值}；注释行记成 {"comment": ...}。"""
    out = []
    for block in body.split("\n\n"):
        if not block:
            continue
        msg: dict = {}
        for line in block.split("\n"):
            if line.startswith(":"):
                msg["comment"] = line[1:].strip()
            else:
                field, _, value = line.partition(": ")
                msg[field] = value
        out.append(msg)
    return out


def _events(body: str) -> list[dict]:
    return [m for m in _parse(body) if "id" in m]


def _types(events: list[dict]) -> list[str]:
    """事件类型只在 data.type 里（S3-D4 去掉了 event: 字段，见 _format_event）。"""
    return [json.loads(e["data"])["type"] for e in events]


# ---------- seq 分配 ----------


async def test_seq_is_per_task_and_starts_at_one(factory) -> None:
    a = await _seed_task(factory, TaskStatus.RUNNING)
    b = await _seed_task(factory, TaskStatus.RUNNING)
    await _append(factory, a, "log", "log")
    await _append(factory, b, "log")
    await _append(factory, a, "log")

    async with factory() as s:
        rows = (await s.execute(text(
            "SELECT task_id, array_agg(seq ORDER BY id) FROM task_events GROUP BY task_id"
        ))).all()
        counters = dict((await s.execute(select(Task.id, Task.event_seq))).all())
    assert dict(rows) == {a: [1, 2, 3], b: [1]}
    assert counters == {a: 3, b: 1}


async def test_second_writer_waits_for_first_commit(factory) -> None:
    """A 拿到 seq=1 后不提交；B 必须卡在行锁上，A 提交后才拿到 2。
    这就是 SSE 游标不会越过未提交事件的原因：小号没提交，大号根本分配不出来。"""
    task_id = await _seed_task(factory, TaskStatus.RUNNING)

    async with factory() as a:
        assert await append_event(a, task_id, attempt=1, type="log", message="A") == 1

        async def writer_b() -> int:
            async with factory() as b:
                seq = await append_event(b, task_id, attempt=1, type="log", message="B")
                await b.commit()
                return seq

        b_task = asyncio.create_task(writer_b())
        await asyncio.sleep(0.3)
        assert not b_task.done(), "B 应该被 A 持有的行锁挡住"
        await a.commit()

    assert await asyncio.wait_for(b_task, 5) == 2


async def test_concurrent_writers_get_contiguous_unique_seqs(factory) -> None:
    task_id = await _seed_task(factory, TaskStatus.RUNNING)

    async def one(i: int) -> int:
        async with factory() as s:
            seq = await append_event(s, task_id, attempt=1, type="log", message=str(i))
            await s.commit()
            return seq

    seqs = await asyncio.gather(*(one(i) for i in range(20)))
    assert sorted(seqs) == list(range(1, 21))


async def test_rollback_leaves_no_gap(factory) -> None:
    """计数器和事件在同一个事务里，回滚一起回滚。对比 BIGSERIAL：回滚会留下永久的空洞。"""
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    async with factory() as s:
        await append_event(s, task_id, attempt=1, type="log", message="lost")
        await s.rollback()
    async with factory() as s:
        assert await append_event(s, task_id, attempt=1, type="log", message="kept") == 1
        await s.commit()


async def test_append_to_missing_task_raises(factory) -> None:
    async with factory() as s:
        with pytest.raises(TaskNotFound):
            await append_event(s, uuid.uuid4(), attempt=1, type="log", message="x")


# ---------- SSE：基本行为 ----------


async def test_unknown_task_404(client) -> None:
    r = await client.get(f"/tasks/{uuid.uuid4()}/events")
    assert r.status_code == 404


async def test_invalid_last_event_id_400(client, factory) -> None:
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    for bad in ("abc", "-1"):
        r = await client.get(f"/tasks/{task_id}/events", headers={"Last-Event-ID": bad})
        assert r.status_code == 400


async def test_finished_task_streams_everything_then_closes(client, factory) -> None:
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    await _append(factory, task_id, "start", "log")
    await _finish(factory, task_id, TaskStatus.SUCCEEDED)

    r = await client.get(f"/tasks/{task_id}/events")

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    msgs = _parse(r.text)
    assert msgs[0] == {"retry": str(settings.sse_retry_ms)}
    events = _events(r.text)
    assert [e["id"] for e in events] == ["1", "2", "3"]
    assert _types(events) == ["start", "log", "done"]
    # 契约：不写 event 字段，否则浏览器 EventSource 的 onmessage 收不到（具名事件按名字投递）
    assert all("event" not in e for e in events)
    data = json.loads(events[2]["data"])
    assert data["seq"] == 3 and data["type"] == "done" and data["message"] == "final"


async def test_multiline_message_stays_one_data_line(client, factory) -> None:
    """message 里有真实换行时，data 仍然只有一行（JSON 转义），不会把一条消息拆坏。"""
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    async with factory() as s:
        await append_event(s, task_id, attempt=1, type="log", message="line1\n\ndata: forged")
        await s.commit()
    await _finish(factory, task_id, TaskStatus.SUCCEEDED)

    events = _events((await client.get(f"/tasks/{task_id}/events")).text)
    assert [e["id"] for e in events] == ["1", "2"]
    assert json.loads(events[0]["data"])["message"] == "line1\n\ndata: forged"


# ---------- SSE：续传 ----------


async def test_resume_with_last_event_id(client, factory) -> None:
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    await _append(factory, task_id, "start", "log")
    await _finish(factory, task_id, TaskStatus.SUCCEEDED)

    r = await client.get(f"/tasks/{task_id}/events", headers={"Last-Event-ID": "1"})
    assert [e["id"] for e in _events(r.text)] == ["2", "3"]


async def test_after_query_param(client, factory) -> None:
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    await _append(factory, task_id, "start", "log")
    await _finish(factory, task_id, TaskStatus.SUCCEEDED)

    r = await client.get(f"/tasks/{task_id}/events", params={"after": 2})
    assert [e["id"] for e in _events(r.text)] == ["3"]


async def test_last_event_id_overrides_after(client, factory) -> None:
    """EventSource 重连时 URL 不变（还带着首次的 ?after=0），真正的进度在请求头里。"""
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    await _append(factory, task_id, "start", "log")
    await _finish(factory, task_id, TaskStatus.SUCCEEDED)

    r = await client.get(
        f"/tasks/{task_id}/events", params={"after": 0}, headers={"Last-Event-ID": "2"}
    )
    assert [e["id"] for e in _events(r.text)] == ["3"]


async def test_finished_and_caught_up_returns_204(client, factory) -> None:
    """已经结束且没有更新的事件：204 让浏览器停止自动重连，而不是每 retry 毫秒连一次。"""
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    await _append(factory, task_id, "start")
    await _finish(factory, task_id, TaskStatus.FAILED, last_type="error")

    r = await client.get(f"/tasks/{task_id}/events", headers={"Last-Event-ID": "2"})
    assert r.status_code == 204
    assert r.text == ""


# ---------- SSE：运行中 ----------


async def test_live_stream_delivers_new_events_and_closes_after_done(client, factory) -> None:
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    await _append(factory, task_id, "start")

    stream = asyncio.create_task(client.get(f"/tasks/{task_id}/events"))
    await asyncio.sleep(0.2)
    await _append(factory, task_id, "log", "log")
    await asyncio.sleep(0.2)
    assert not stream.done(), "任务还在运行，流不应该结束"
    await _finish(factory, task_id, TaskStatus.SUCCEEDED)

    r = await asyncio.wait_for(stream, 5)
    events = _events(r.text)
    assert [e["id"] for e in events] == ["1", "2", "3", "4"]
    assert _types(events)[-1] == "done"


async def test_cancelled_task_closes_stream(client, factory) -> None:
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    stream = asyncio.create_task(client.get(f"/tasks/{task_id}/events"))
    await asyncio.sleep(0.2)
    await _finish(factory, task_id, TaskStatus.CANCELLED, last_type="cancelled")

    r = await asyncio.wait_for(stream, 5)
    assert _types(_events(r.text)) == ["cancelled"]


async def test_heartbeat_when_idle(client, factory, monkeypatch) -> None:
    monkeypatch.setattr(settings, "sse_heartbeat_interval", 0.1)
    task_id = await _seed_task(factory, TaskStatus.RUNNING)

    stream = asyncio.create_task(client.get(f"/tasks/{task_id}/events"))
    await asyncio.sleep(0.5)
    await _finish(factory, task_id, TaskStatus.SUCCEEDED)

    msgs = _parse((await asyncio.wait_for(stream, 5)).text)
    assert {"comment": "ping"} in msgs


async def test_backlog_larger_than_batch_is_fully_delivered(client, factory, monkeypatch) -> None:
    monkeypatch.setattr(settings, "sse_batch_size", 3)
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    await _append(factory, task_id, *["log"] * 7)
    await _finish(factory, task_id, TaskStatus.SUCCEEDED)

    events = _events((await client.get(f"/tasks/{task_id}/events")).text)
    assert [int(e["id"]) for e in events] == list(range(1, 9))


async def test_stream_does_not_hold_a_transaction_open(client, factory, engine) -> None:
    """推流期间睡眠时不能留 idle in transaction：占着连接池，还会挡住 VACUUM。"""
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    stream = asyncio.create_task(client.get(f"/tasks/{task_id}/events"))
    await asyncio.sleep(0.3)

    async with engine.connect() as conn:
        idle_in_tx = await conn.scalar(text(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() "
            "AND state LIKE 'idle in transaction%'"
        ))
    assert idle_in_tx == 0

    await _finish(factory, task_id, TaskStatus.SUCCEEDED)
    await asyncio.wait_for(stream, 5)


# ---------- 先读状态、再读事件 ----------


class _CommitBetweenQueries:
    """包一层 session：第一次查询返回后、第二次查询之前，插进一次"worker 提交终态"。
    不看 _poll_once 用的是 scalar 还是 execute，只看查询的先后顺序。"""

    def __init__(self, session, on_first_query):
        self._s = session
        self._hook = on_first_query

    async def _after(self, result):
        if self._hook is not None:
            hook, self._hook = self._hook, None
            await hook()
        return result

    async def scalar(self, *a, **kw):
        return await self._after(await self._s.scalar(*a, **kw))

    async def execute(self, *a, **kw):
        return await self._after(await self._s.execute(*a, **kw))


async def test_poll_never_sees_terminal_without_final_event(factory) -> None:
    """不变量：一轮查询里如果读到终态，读到的事件里必须已经有最后那条 done。
    把 _poll_once 改成先读事件、后读状态，这个用例就会失败（会看到终态却漏掉 done，流提前关闭）。"""
    from app.api.events import TERMINAL, _poll_once

    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    await _append(factory, task_id, "start")

    async with factory() as s:
        proxy = _CommitBetweenQueries(
            s, lambda: _finish(factory, task_id, TaskStatus.SUCCEEDED)
        )
        status, rows = await _poll_once(proxy, task_id, cursor=0)

    types = [r.type for r in rows]
    if status in TERMINAL:
        assert "done" in types, f"看到 {status} 却没有 done：{types}"


async def test_ephemeral_stream_delta_forwarded_without_id_or_db_rows(client, factory) -> None:
    """临时流式增量经 Redis 直推 SSE：不带 id:（不污染 Last-Event-ID）、不进数据库。"""
    task_id = await _seed_task(factory, TaskStatus.RUNNING)
    await _append(factory, task_id, "start")

    async def produce() -> None:
        await asyncio.sleep(0.15)
        await publish_stream(task_id, 1, "assistant_delta", "你好，")
        await publish_stream(task_id, 1, "assistant_delta", "世界")
        await asyncio.sleep(0.15)
        await _finish(factory, task_id, TaskStatus.SUCCEEDED)

    producer = asyncio.create_task(produce())
    try:
        resp = await asyncio.wait_for(client.get(f"/tasks/{task_id}/events"), 5)
    finally:
        await producer

    assert resp.status_code == 200
    msgs = _parse(resp.text)
    ephemerals = [m for m in msgs if "data" in m and "id" not in m]
    persisted = [m for m in msgs if "id" in m]
    assert ephemerals, f"没收到临时流式帧：{msgs}"
    combined = "".join(json.loads(m["data"])["delta"] for m in ephemerals)
    assert combined == "你好，世界"
    assert all(json.loads(m["data"])["ephemeral"] is True for m in ephemerals)
    assert _types(persisted) == ["start", "done"]
