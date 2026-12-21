"""LLM 代理（P0）：沙箱唯一能访问的服务。验假 key → 检查 → 换真 key → 转发 → 记用量。

Rove 把 LLM_BASE_URL 指到这里，以为自己在直连厂商。只有一个业务接口 POST /v1/messages（Anthropic Messages 协议）。

读的顺序：messages（一次调用的主线）→ _pump（边收边转，结束时记账）。
只能跑一个进程：同一任务的并发数记在内存里，多开几个的话每个各数各的。
"""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import install_error_handlers
from app.core import secretbox
from app.core.config import settings
from app.core.logging import setup_logging
from app.db.session import get_sessionmaker
from app.proxy.meter import Meter
from app.proxy.policy import Rejected, check_request
from app.services.llm_access import Grant, find_grant
from app.services.llm_providers import PROVIDERS
from app.services.usage import add_call

logger = logging.getLogger("app.proxy")

MAX_REQUEST_BYTES = 32 << 20
MAX_ERROR_BYTES = 64 << 10
# 请求头和响应头都只放行这几个：沙箱不能夹带自己的凭证，也不能用 anthropic-beta 打开厂商的联网功能
_REQUEST_HEADERS = ("content-type", "accept", "anthropic-version")
_RESPONSE_HEADERS = ("content-type", "request-id", "retry-after")

SessionMaker = Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)]


class Slots:
    """每个任务同时最多 n 个调用，多的排队。没人用的任务不留在字典里，否则会一直变大。"""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._tasks: dict[uuid.UUID, tuple[asyncio.Semaphore, int]] = {}

    async def acquire(self, task_id: uuid.UUID) -> None:
        sem, users = self._tasks.get(task_id, (asyncio.Semaphore(self._limit), 0))
        self._tasks[task_id] = (sem, users + 1)  # 排队的也算在用，不能把别人正等着的信号量删掉
        try:
            await sem.acquire()
        except BaseException:
            self._forget(task_id)
            raise

    def release(self, task_id: uuid.UUID) -> None:
        self._tasks[task_id][0].release()
        self._forget(task_id)

    def _forget(self, task_id: uuid.UUID) -> None:
        sem, users = self._tasks[task_id]
        if users == 1:
            del self._tasks[task_id]
        else:
            self._tasks[task_id] = (sem, users - 1)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.slots = Slots(settings.llm_max_concurrent_calls)
    app.state.pumps = set()
    async with httpx.AsyncClient(
        follow_redirects=False,  # 跟着跳转走，就可能被带进内网（SSRF），真 key 也会一起送过去
        trust_env=False,  # 不理会 HTTP_PROXY 之类的环境变量：带着真 key 的请求走哪条路，只由代码决定
        # read 是两段数据之间的间隔，不是总时长：模型长时间思考时也会发 ping
        timeout=httpx.Timeout(connect=10, read=300, write=60, pool=60),
        limits=httpx.Limits(max_connections=200),
    ) as client:
        app.state.client = client
        yield
        if app.state.pumps:  # 退出前让正在进行的调用收尾，否则它们的用量记不上
            await asyncio.wait(app.state.pumps, timeout=20)


setup_logging()
# 不开 /docs 和 /openapi.json：这里面对的是不可信的代码，多一个接口就多一点东西可试
app = FastAPI(title="Houston LLM proxy", openapi_url=None, lifespan=lifespan)
install_error_handlers(app)


@app.get("/health")
async def health():
    return {"status": "ok"}


def _error(status: int, kind: str, message: str) -> JSONResponse:
    """和厂商的错误格式一样，SDK 才认得出来。SDK 会自动重试 429 和 5xx，所以重试没用的错误都用 4xx。"""
    return JSONResponse({"type": "error", "error": {"type": kind, "message": f"Houston: {message}"}}, status)


def _token(request: Request) -> str:
    scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
    return request.headers.get("x-api-key") or (bearer if scheme.lower() == "bearer" else "")


async def _read_body(request: Request) -> bytes | None:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REQUEST_BYTES:
            return None
    return bytes(body)


@app.post("/v1/messages")
async def messages(request: Request, sessionmaker: SessionMaker) -> Response:
    async def look_up() -> Grant | None:
        async with sessionmaker() as s:  # 短 session：不能在等厂商的几十秒里占着数据库连接
            return await find_grant(s, _token(request))

    grant = await look_up()
    if grant is None:
        return _error(401, "authentication_error", "this credential is not valid for a running task")
    raw = await _read_body(request)
    if raw is None:
        return _error(413, "request_too_large", "request body too large")
    try:
        body = json.loads(raw)
        check_request(body, grant.models)
    except Rejected as e:
        return _error(400, "invalid_request_error", str(e))
    except (ValueError, RecursionError):
        return _error(400, "invalid_request_error", "request body is not valid JSON")

    slots: Slots = request.app.state.slots
    task_id = grant.task_id
    await slots.acquire(task_id)
    handed_over = False  # 名额交给 _pump 之后由它归还
    try:
        if await request.is_disconnected():  # 排队时对方已经放弃了，不要再替它花钱
            return Response(status_code=499)
        # 排队可能等了很久，这期间任务可能结束了，前一个调用也刚记完账：重新查一次
        grant = await look_up()
        if grant is None:
            return _error(401, "authentication_error", "this credential is not valid for a running task")
        if grant.key_id is None:
            return _error(403, "permission_error", "the LLM key for this task has been deleted")
        if grant.max_tokens is not None and grant.used_tokens >= grant.max_tokens:
            logger.warning("token limit reached task_id=%s used=%s", grant.task_id, grant.used_tokens)
            return _error(400, "invalid_request_error",
                          f"token limit for this task reached ({grant.used_tokens} of {grant.max_tokens})")
        try:
            real_key = secretbox.decrypt(grant.key_ciphertext, grant.user_id, grant.key_id, grant.provider)
        except secretbox.SecretBoxError as e:
            logger.error("cannot decrypt LLM key key_id=%s: %s", grant.key_id, e)
            return _error(403, "permission_error", "the saved LLM key cannot be read, please enter it again")

        provider = PROVIDERS[grant.provider]
        headers = {h: request.headers[h] for h in _REQUEST_HEADERS if h in request.headers}
        headers["accept-encoding"] = "identity"  # 不要压缩，否则读不出里面的用量
        headers |= provider.auth_headers(real_key)
        client: httpx.AsyncClient = request.app.state.client
        try:
            upstream = await client.send(
                # 用解析后的 body 重新生成，不转发原始字节：JSON 里同一个字段写两遍时，
                # 我们检查的是后一个，厂商用的可能是前一个，检查就被绕过了
                client.build_request("POST", f"{provider.base_url}/v1/messages", headers=headers,
                                     content=json.dumps(body).encode()),
                stream=True,
            )
        except httpx.HTTPError as e:
            logger.warning("upstream unreachable task_id=%s provider=%s: %s", grant.task_id, provider.id, type(e).__name__)
            return _error(502, "api_error", "cannot reach the model provider")

        if not upstream.is_success:
            return await _relay_error(upstream, real_key, grant)

        streaming = upstream.headers.get("content-type", "").startswith("text/event-stream")
        queue: asyncio.Queue[bytes | Exception | None] = asyncio.Queue()
        pump = asyncio.create_task(
            _pump(upstream, queue, Meter(streaming=streaming), grant, body["model"], sessionmaker, slots)
        )
        handed_over = True
        request.app.state.pumps.add(pump)  # 留一个引用，否则任务可能在半路被垃圾回收
        pump.add_done_callback(request.app.state.pumps.discard)
        return StreamingResponse(_drain(queue), upstream.status_code, _pass_headers(upstream))
    finally:
        if not handed_over:
            slots.release(task_id)


def _pass_headers(upstream: httpx.Response) -> dict[str, str]:
    return {h: upstream.headers[h] for h in _RESPONSE_HEADERS if h in upstream.headers}


async def _relay_error(upstream: httpx.Response, real_key: str, grant: Grant) -> Response:
    """厂商的错误原样转回去（key 无效、余额不足、限流……），Rove 按它分类。"""
    body = bytearray()
    try:
        async for chunk in upstream.aiter_bytes():
            body += chunk
            if len(body) > MAX_ERROR_BYTES:
                break
    except httpx.HTTPError:
        pass
    finally:
        await upstream.aclose()
    logger.warning("upstream error task_id=%s provider=%s status=%s", grant.task_id, grant.provider, upstream.status_code)
    if upstream.status_code < 400:  # 跳转：不跟，也不把地址告诉沙箱
        return _error(502, "api_error", "unexpected redirect from the model provider")
    # 有的厂商会在错误信息里带上收到的 key
    return Response(bytes(body).replace(real_key.encode(), b"***"), upstream.status_code, _pass_headers(upstream))


async def _drain(queue: asyncio.Queue) -> AsyncIterator[bytes]:
    while (item := await queue.get()) is not None:
        if isinstance(item, Exception):
            raise item  # 中途断了：让连接非正常断开，SDK 才知道回答不完整，不能当成正常结束
        yield item


async def _pump(
    upstream: httpx.Response, queue: asyncio.Queue, meter: Meter, grant: Grant, model: str,
    sessionmaker: async_sessionmaker[AsyncSession], slots: Slots,
) -> None:  # fmt: skip
    """从厂商收一段就放进队列一段，收完记账。单独一个任务，不受沙箱断开影响。

    如果沙箱一断开就停：输出用量在最后才出现，Agent 每次都在结尾前断开，就能一直用而不被计入上限。
    """
    failure: Exception | None = None
    try:
        async for chunk in upstream.aiter_bytes():
            meter.feed(chunk)
            queue.put_nowait(chunk)
    except httpx.HTTPError as e:
        logger.warning("upstream broke mid-response task_id=%s: %s", grant.task_id, type(e).__name__)
        failure = e
    finally:
        # 先记账再告诉对方"结束了"：它读完再发下一次调用时，这一次的用量已经在库里了
        try:
            await upstream.aclose()
            await _record(sessionmaker, grant, model, meter)
        finally:
            slots.release(grant.task_id)
            queue.put_nowait(failure)


async def _record(sessionmaker: async_sessionmaker[AsyncSession], grant: Grant, model: str, meter: Meter) -> None:
    totals = meter.totals()
    for delay in (0.2, 1, 3, None):
        try:
            async with sessionmaker() as s:
                await add_call(s, grant.task_id, attempt=grant.attempt, model=model, totals=totals)
                await s.commit()
            break
        except Exception as e:
            # 每次是累加：COMMIT 成功但回复丢了的话，重试会多记一次。宁可多记，不能让用量悄悄消失
            if delay is None:
                logger.exception("usage lost task_id=%s model=%s totals=%s", grant.task_id, model, totals)
                return
            logger.warning("recording usage failed, retrying task_id=%s: %s", grant.task_id, type(e).__name__)
            await asyncio.sleep(delay)
    logger.info("llm call task_id=%s attempt=%s model=%s input=%s cache_read=%s cache_write=%s output=%s",
                grant.task_id, grant.attempt, model, totals.input_tokens, totals.cache_read_tokens,
                totals.cache_write_tokens, totals.output_tokens)  # fmt: skip
