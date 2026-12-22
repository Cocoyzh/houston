"""任务事件流：SSE + 断线续传（S3-D1）。

GET /tasks/{task_id}/events
  - 游标是任务内序号 seq（见 TaskEvent.seq），不是全局自增 id。
  - 从哪里开始：Last-Event-ID 请求头 > ?after= 查询参数 > 从头（0）。
    浏览器 EventSource 重连时自动带上 Last-Event-ID，但 URL 不变，还是首次连接时的 ?after=，
    所以请求头必须优先，否则每次重连都会从最初的位置重发。
  - 什么时候结束：任务处于终态，并且这之前的事件都已发完。
    连上来时就已经结束且没有新事件 → 204，让浏览器停止自动重连。
  - 什么时候查库（S3-D5）：先订阅 Redis 频道 task:<id>，再按游标查库补齐，之后等通知；
    通知只是"门铃"，内容不用，醒来照样按游标查库，数据库仍是唯一真相源。
    pub/sub 至多一次，所以等通知有兜底超时；Redis 不可用时退化成定时轮询，只是慢一些。
"""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from redis.asyncio.client import PubSub
from redis.exceptions import RedisError

from app.api.deps import CurrentUser
from app.core.config import settings
from app.core.redis import get_redis
from app.db.session import get_sessionmaker
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.services.notify import task_channel
from app.services.state_machine import TERMINAL_STATUSES

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tasks", tags=["events"])

# 和状态机共用一份终态集合：S4-D2 加 DEAD 时这里漏改过的话，SSE 会对着一个 DEAD 任务一直等下去
TERMINAL = TERMINAL_STATUSES


def _format_event(row) -> str:
    """一条 SSE 消息。data 必须是单行：json.dumps 会把正文里的换行转义成 \\n，
    否则 message 里一个真实的换行就会把这条消息截断，后半截被浏览器当成新字段。

    故意不写 `event:` 字段（S3-D4）：浏览器 EventSource 按 event 名精确投递，
    没写 event 的才进 onmessage；写了 `event: tool_call` 而前端没登记这个名字，消息会被静默丢弃。
    事件类型会随 Rove 协议增长（rove.py 的 ALLOWED_EVENT_TYPES），所以类型只放在 data.type 里，
    前端一个 onmessage 收全部，未知类型兜底显示。tests/test_events_sse.py 断言了没有 event 字段。"""
    data = json.dumps(
        {
            "seq": row.seq,
            "type": row.type,
            "attempt": row.attempt,
            "message": row.message,
            "payload": row.payload,
            "created_at": row.created_at.isoformat(),
        },
        ensure_ascii=False,
    )
    return f"id: {row.seq}\ndata: {data}\n\n"


def _format_ephemeral(item: dict) -> str:
    """不落库的临时流式增量帧：故意不写 id:，浏览器断线重连时 Last-Event-ID 仍停在上一条落库事件的 seq。"""
    data = json.dumps(
        {
            "seq": 0,
            "ephemeral": True,
            "type": item["type"],
            "attempt": item.get("attempt", 0),
            "delta": item.get("delta", ""),
        },
        ensure_ascii=False,
    )
    return f"data: {data}\n\n"


def _classify_pubsub_msg(msg: dict) -> tuple[bool, dict | None]:
    """区分门铃通知（"1" → 查库）与临时流式增量（{"ephemeral": true, ...} → 直接转发）。"""
    raw = msg.get("data")
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str) and raw.startswith("{"):
        try:
            doc = json.loads(raw)
        except ValueError:
            return True, None
        if isinstance(doc, dict) and doc.get("ephemeral") is True and isinstance(doc.get("type"), str):
            return False, doc
    return True, None


async def _poll_once(
    session: AsyncSession, task_id: uuid.UUID, cursor: int
) -> tuple[TaskStatus | None, list]:
    """一轮查询：先读状态，再读事件，顺序不能反。

    worker 把终态和最后一条 done/error 事件放在同一个事务里提交。先读状态：
      - 读到终态 → 那个事务已经提交，之后的事件查询（READ COMMITTED 下是新快照）一定看得到 done；
      - 读到非终态 → 本轮不会结束，下一轮再看，不会漏。
    反过来先读事件、后读状态，两次查询之间恰好提交的话，会看到终态却没拿到 done，流就提前关了。
    """
    task_status = await session.scalar(select(Task.status).where(Task.id == task_id))
    rows = (
        await session.execute(
            select(
                TaskEvent.seq,
                TaskEvent.type,
                TaskEvent.attempt,
                TaskEvent.message,
                TaskEvent.payload,
                TaskEvent.created_at,
            )
            .where(TaskEvent.task_id == task_id, TaskEvent.seq > cursor)
            .order_by(TaskEvent.seq)
            .limit(settings.sse_batch_size)
        )
    ).all()
    return task_status, rows


class _Doorbell:
    """读者这一侧的门铃：每条 SSE 一个订阅连接（S3-D5 先做最简单的方案，见 journal 遗留）。

    订阅成功：wait 等到通知或超时就返回。
    订阅失败、或者中途连接断了：退化成 sleep(sse_poll_interval)，也就是 S3-D1 的轮询，
    这条流之后都不再尝试订阅，下次重连时再试。
    """

    def __init__(self, task_id: uuid.UUID) -> None:
        self._task_id = task_id
        self._pubsub: PubSub | None = None

    async def open(self) -> None:
        pubsub = get_redis().pubsub()
        try:
            await pubsub.subscribe(task_channel(self._task_id))
            # subscribe() 只是把命令发出去。必须等到 Redis 回了订阅确认才算真正订上：
            # 在这之前 worker 的 PUBLISH 先被 Redis 处理的话，这条通知不会投递给我们。
            # 确认之后再查库，"先订阅、后补查"的顺序才真正成立
            ack = await pubsub.get_message(timeout=1.0)
            if ack is None or ack["type"] != "subscribe":
                raise RedisError(f"no subscribe ack: {ack!r}")
        except (RedisError, OSError) as e:
            logger.warning(
                "sse subscribe failed task_id=%s, fallback to polling: %s: %s",
                self._task_id, type(e).__name__, e,
            )
            await _close_quietly(pubsub)
            return
        self._pubsub = pubsub

    async def wait(self, timeout: float) -> tuple[bool, list[dict]]:
        """最多等 timeout 秒。返回 (是否需要查库, 期间收到的临时流式增量列表)。"""
        if self._pubsub is None:
            await asyncio.sleep(min(settings.sse_poll_interval, timeout))
            return True, []
        try:
            msg = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=timeout)
            if msg is None:
                return False, []
            db_woken = False
            ephemerals: list[dict] = []

            def consume(m: dict) -> None:
                nonlocal db_woken
                is_db, ep = _classify_pubsub_msg(m)
                if is_db:
                    db_woken = True
                elif ep is not None:
                    # 合并连续同类型的流式增量，减少 SSE 帧数量
                    if (
                        ephemerals
                        and ephemerals[-1]["type"] == ep["type"]
                        and ephemerals[-1].get("attempt") == ep.get("attempt")
                        and isinstance(ep.get("delta"), str)
                    ):
                        ephemerals[-1]["delta"] = str(ephemerals[-1].get("delta", "")) + ep["delta"]
                    else:
                        ephemerals.append(dict(ep))

            consume(msg)
            # 醒来后把此刻已攒下的通知和增量一起读空
            while (
                nxt := await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=0)
            ) is not None:
                consume(nxt)
            return db_woken, ephemerals
        except (RedisError, OSError) as e:
            logger.warning(
                "sse subscription lost task_id=%s, fallback to polling: %s: %s",
                self._task_id, type(e).__name__, e,
            )
            await _close_quietly(self._pubsub)
            self._pubsub = None
            return True, []

    async def close(self) -> None:
        if self._pubsub is not None:
            await _close_quietly(self._pubsub)
            self._pubsub = None


async def _close_quietly(pubsub: PubSub) -> None:
    """关掉订阅连接，Redis 状态不明时也不让异常盖过流本身的结束原因。"""
    try:
        await pubsub.aclose()
    except (RedisError, OSError):
        pass


async def _event_stream(
    sessionmaker: async_sessionmaker[AsyncSession], task_id: uuid.UUID, cursor: int
) -> AsyncIterator[str]:
    yield f"retry: {settings.sse_retry_ms}\n\n"
    last_write = time.monotonic()
    last_db_poll = 0.0
    need_poll = True
    reason = "client_disconnected"  # 客户端断开时 Starlette 取消本生成器，走不到下面的赋值
    doorbell = _Doorbell(task_id)
    try:
        # 先订阅，再进循环：循环第一轮的查库就是"补查"。
        # 反过来（先查后订）的话，两步之间提交的事件既不在查询结果里，通知也没人收，要等兜底超时
        await doorbell.open()
        while True:
            if need_poll:
                # 每轮一个短 session：查完就关，连接还回池子，事务也随之结束。
                # 睡眠期间不占连接，也不留 idle in transaction（长事务会挡住 VACUUM）
                async with sessionmaker() as session:
                    task_status, rows = await _poll_once(session, task_id, cursor)
                last_db_poll = time.monotonic()

                if task_status is None:
                    reason = "task_deleted"
                    return

                for row in rows:
                    yield _format_event(row)
                    cursor = row.seq
                if rows:
                    last_write = time.monotonic()

                if len(rows) == settings.sse_batch_size:
                    continue  # 还有积压：不睡眠也不结束，立刻读下一批

                if task_status in TERMINAL:
                    reason = f"task_{task_status.value}"
                    return

            now = time.monotonic()
            if now - last_write >= settings.sse_heartbeat_interval:
                yield ": ping\n\n"
                last_write = now

            # 原来是 sleep(sse_poll_interval)。等通知的上限不能超过离下一次心跳或兜底查库的时间
            until_heartbeat = settings.sse_heartbeat_interval - (now - last_write)
            until_poll = settings.sse_notify_timeout - (now - last_db_poll)
            db_woken, ephemerals = await doorbell.wait(max(0.0, min(until_poll, until_heartbeat)))
            for ep in ephemerals:
                yield _format_ephemeral(ep)
                last_write = time.monotonic()
            # 只有收到门铃或到达兜底超时才查库：纯流式增量期间零数据库查询
            need_poll = db_woken or (time.monotonic() - last_db_poll >= settings.sse_notify_timeout)
    finally:
        await doorbell.close()
        logger.info("sse closed task_id=%s cursor=%s reason=%s", task_id, cursor, reason)


def _parse_cursor(last_event_id: str | None, after: int | None) -> int:
    if last_event_id is not None:
        try:
            cursor = int(last_event_id)
        except ValueError:
            cursor = -1
        if cursor < 0:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Invalid Last-Event-ID")
        return cursor
    return after if after is not None else 0


@router.get("/{task_id}/events")
async def stream_task_events(
    task_id: uuid.UUID,
    user: CurrentUser,
    sessionmaker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    after: Annotated[
        int | None, Query(ge=0, description="从这个 seq 之后开始推送（首次连接用，便于 curl 调试）")
    ] = None,
    last_event_id: Annotated[
        str | None, Header(description="EventSource 重连时自动携带，优先于 after")
    ] = None,
):
    """以 SSE 推送任务事件。任务到达终态且事件发完后，服务端主动结束响应。

    前端收到 done / error 事件后应主动 es.close()；漏了也不要紧，下一次重连会拿到 204。

    归属只在打开时检查一次（S5-D2）：任务的 user_id 不会变，推流的每一轮不用再查。
    已知限制：流打开之后 JWT 过期或 API Key 被作废，这条流会继续推到任务结束或断线，下次重连才会被拒绝。
    """
    cursor = _parse_cursor(last_event_id, after)

    # 状态码必须在开始推流之前决定：响应头一旦以 200 发出就改不了了
    async with sessionmaker() as session:
        # 不存在和不是自己的，都是同一个 404
        owned = await session.scalar(select(Task.id).where(Task.id == task_id, Task.user_id == user.id))
        if owned is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Task not found")
        task_status, rows = await _poll_once(session, task_id, cursor)
    if task_status in TERMINAL and not rows:
        # 已经结束、也没有更新的事件了。浏览器的 EventSource 把"服务端正常关闭"当成断线，
        # 会带着 Last-Event-ID 无限重连；按 SSE 规范，只有 204 能让它停下
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    logger.info("sse open task_id=%s cursor=%s", task_id, cursor)
    return StreamingResponse(
        _event_stream(sessionmaker, task_id, cursor),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # nginx 默认会缓冲上游响应，攒够了才发给浏览器，SSE 就不"实时"了
            "X-Accel-Buffering": "no",
        },
    )
