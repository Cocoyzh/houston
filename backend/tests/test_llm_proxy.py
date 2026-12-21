"""P0 第 2 步：LLM 代理。真的 Anthropic SDK → 代理 → 假厂商，三方都走真实的 TCP 连接，不花钱。"""

import asyncio
import contextlib
import json
import socket
import uuid
from dataclasses import dataclass, field, replace

import anthropic
import httpx
import pytest
import uvicorn
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route

from app.core import secretbox
from app.core.config import settings
from app.db.session import get_sessionmaker
from app.models.llm_key import LlmKey
from app.models.task import Task, TaskStatus
from app.models.usage_record import UsageRecord
from app.models.user import User
from app.proxy.main import app as proxy_app
from app.proxy.meter import Meter
from app.proxy.policy import Rejected, check_request
from app.services.llm_access import new_token, store_token
from app.services.llm_providers import PROVIDERS
from app.services.usage import UsageTotals, add_call

REAL_KEY = "sk-real-0123456789-TOP-SECRET"
ASK = {"model": "big", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}


def sse(type_: str, **data) -> bytes:
    return f"event: {type_}\ndata: {json.dumps({'type': type_, **data})}\n\n".encode()


START = sse("message_start", message={
    "id": "m1", "type": "message", "role": "assistant", "model": "big", "content": [], "stop_reason": None,
    "stop_sequence": None,
    "usage": {"input_tokens": 100, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 3, "output_tokens": 1},
})  # fmt: skip
TEXT_1 = sse("content_block_start", index=0, content_block={"type": "text", "text": ""}) + sse(
    "content_block_delta", index=0, delta={"type": "text_delta", "text": "你好"})  # fmt: skip
TEXT_2 = sse("content_block_delta", index=0, delta={"type": "text_delta", "text": "，世界"}) + sse(
    "content_block_stop", index=0)  # fmt: skip
END = sse("message_delta", delta={"stop_reason": "end_turn", "stop_sequence": None}, usage={"output_tokens": 7}) + sse(
    "message_stop")  # fmt: skip
ONE_CALL = UsageTotals(calls=1, input_tokens=100, cache_read_tokens=20, cache_write_tokens=3, output_tokens=7)


@dataclass
class Vendor:
    """假厂商。mode 决定怎么回答；gate 让测试决定后半段什么时候发。"""

    mode: str = "stream"
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    requests: list[tuple[dict, dict]] = field(default_factory=list)
    active: int = 0
    peak: int = 0
    redirect_hits: int = 0

    async def handle(self, request: Request) -> Response:
        self.requests.append((dict(request.headers), await request.json()))
        if self.mode == "bad_key":
            error = {"type": "authentication_error", "message": f"invalid key {REAL_KEY}"}
            return JSONResponse({"type": "error", "error": error}, 401)
        if self.mode == "redirect":
            return RedirectResponse("/internal", 307)
        if self.mode == "json":
            usage = {"input_tokens": 100, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 3, "output_tokens": 7}
            return JSONResponse({"id": "m", "type": "message", "role": "assistant", "model": "big", "stop_reason": "end_turn",
                                 "stop_sequence": None, "content": [{"type": "text", "text": "ok"}], "usage": usage})
        return StreamingResponse(self._stream(), media_type="text/event-stream", headers={"x-vendor-secret": "1"})

    async def _stream(self):
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            yield START
            yield TEXT_1
            await self.gate.wait()
            if self.mode == "break":
                raise RuntimeError("vendor crashed")
            yield TEXT_2
            yield END
        finally:
            self.active -= 1

    async def internal(self, request: Request) -> Response:
        self.redirect_hits += 1
        return JSONResponse({"secret": "internal"})


@contextlib.asynccontextmanager
async def serve(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="on", timeout_graceful_shutdown=2))
    running = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        assert not running.done(), running.exception()
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        await running


@dataclass
class World:
    url: str
    vendor: Vendor
    sessions: async_sessionmaker
    task_id: uuid.UUID
    key_id: uuid.UUID
    token: str

    def sdk(self, token: str | None = None) -> anthropic.AsyncAnthropic:
        return anthropic.AsyncAnthropic(base_url=self.url, api_key=token or self.token, max_retries=0)

    async def post(self, body=ASK, *, token: str | None = None, headers: dict | None = None, content=None):
        async with httpx.AsyncClient(timeout=10) as c:
            return await c.post(f"{self.url}/v1/messages", headers={"x-api-key": token or self.token, **(headers or {})},
                                **({"content": content} if content is not None else {"json": body}))

    async def set(self, model, id_, **values) -> None:
        async with self.sessions() as s:
            await s.execute(update(model).where(model.id == id_).values(**values))
            await s.commit()

    async def usage(self) -> list[UsageRecord]:
        async with self.sessions() as s:
            return list(await s.scalars(select(UsageRecord).order_by(UsageRecord.attempt, UsageRecord.model)))

    async def issue(self, attempt: int) -> str:
        token = new_token(self.task_id, attempt)
        async with self.sessions() as s:
            assert await store_token(s, self.task_id, attempt, token)
            await s.commit()
        return token


@pytest.fixture
async def world(engine, monkeypatch):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    vendor = Vendor()
    vendor.gate.set()
    async with sessions() as s:
        user = User(username="alice")
        s.add(user)
        await s.flush()
        key_id = uuid.uuid4()
        s.add(LlmKey(id=key_id, user_id=user.id, name="k", provider="deepseek", model="big", key_hint="CRET",
                     key_ciphertext=secretbox.encrypt(REAL_KEY, user.id, key_id, "deepseek"), max_tokens_per_task=None))
        await s.flush()
        task = Task(title="t", prompt="p", user_id=user.id, status=TaskStatus.RUNNING, attempt=1,
                    llm_key_id=key_id, llm_model="big", llm_fast_model="small")
        s.add(task)
        await s.commit()
    proxy_app.dependency_overrides[get_sessionmaker] = lambda: sessions
    routes = [Route("/anthropic/v1/messages", vendor.handle, methods=["POST"]),
              Route("/anthropic/v1/internal", vendor.internal, methods=["GET", "POST"]),
              Route("/internal", vendor.internal, methods=["GET", "POST"])]
    async with serve(Starlette(routes=routes)) as vendor_url, serve(proxy_app) as url:
        monkeypatch.setitem(PROVIDERS, "deepseek", replace(PROVIDERS["deepseek"], base_url=f"{vendor_url}/anthropic"))
        w = World(url, vendor, sessions, task.id, key_id, "")
        w.token = await w.issue(1)
        yield w
        vendor.gate.set()  # 用例失败时也别让厂商卡住，否则服务器关不掉
    proxy_app.dependency_overrides.clear()


def totals(r: UsageRecord) -> UsageTotals:
    return UsageTotals(r.calls, r.input_tokens, r.cache_read_tokens, r.cache_write_tokens, r.output_tokens)


async def until(check) -> None:
    async with asyncio.timeout(5):
        while not await check():
            await asyncio.sleep(0.01)


# ---------- 正常调用 ----------


async def test_sdk_stream_arrives_piece_by_piece_and_is_metered(world):
    world.vendor.gate.clear()
    pieces = []
    async with world.sdk().messages.stream(**ASK) as stream:
        async for text in stream.text_stream:
            pieces.append(text)
            # 厂商还没写后半段，前半段就已经到了：证明没有攒着。攒着的话这里永远等不到，用例会超时
            world.vendor.gate.set()
        final = await stream.get_final_message()
    assert pieces == ["你好", "，世界"] and final.usage.output_tokens == 7
    [row] = await world.usage()
    assert (row.task_id, row.attempt, row.model, totals(row)) == (world.task_id, 1, "big", ONE_CALL)


async def test_vendor_gets_real_key_and_sandbox_never_sees_it(world):
    r = await world.post(headers={"authorization": "Bearer x", "anthropic-beta": "mcp-client", "cookie": "a=b", "x-evil": "1"})
    sent, body = world.vendor.requests[0]
    assert r.status_code == 200 and body == ASK
    assert sent["x-api-key"] == REAL_KEY and world.token not in str(sent)
    assert not {"authorization", "anthropic-beta", "cookie", "x-evil"} & set(sent)
    assert REAL_KEY not in r.text + str(r.headers) and "x-vendor-secret" not in r.headers


async def test_bearer_provider_gets_key_in_authorization():
    assert PROVIDERS["minimax"].auth_headers("k") == {"authorization": "Bearer k"}
    assert PROVIDERS["anthropic"].auth_headers("k") == {"x-api-key": "k"}


async def test_non_streaming_call_is_metered_too(world):
    world.vendor.mode = "json"
    message = await world.sdk().messages.create(**ASK)
    assert message.content[0].text == "ok"
    assert [totals(r) for r in await world.usage()] == [ONE_CALL]


async def test_calls_add_up_per_model(world):
    for model in ("big", "big", "small"):
        assert (await world.post(ASK | {"model": model})).status_code == 200
    assert [(r.model, r.calls, r.input_tokens, r.output_tokens) for r in await world.usage()] == [
        ("big", 2, 200, 14), ("small", 1, 100, 7)]  # fmt: skip


async def test_concurrent_add_loses_nothing(world):
    async def add():
        async with world.sessions() as s:
            await add_call(s, world.task_id, attempt=1, model="big", totals=ONE_CALL)
            await s.commit()

    await asyncio.gather(*(add() for _ in range(20)))
    [row] = await world.usage()
    assert (row.calls, row.input_tokens, row.output_tokens) == (20, 2000, 140)


# ---------- 假 key 的有效期 ----------


@pytest.mark.parametrize("status", [s for s in TaskStatus if s is not TaskStatus.RUNNING])
async def test_credential_dies_when_task_stops_running(world, status):
    assert (await world.post()).status_code == 200
    await world.set(Task, world.task_id, status=status)
    with pytest.raises(anthropic.AuthenticationError):
        await world.sdk().messages.create(**ASK)
    assert len(world.vendor.requests) == 1


async def test_old_attempt_credential_is_dead_even_before_new_one_is_issued(world):
    old = world.token
    await world.set(Task, world.task_id, attempt=2)  # 已被重新认领，新凭证还没写进库：库里还是旧的哈希
    assert (await world.post(token=old)).status_code == 401
    new = await world.issue(2)
    assert (await world.post(token=old)).status_code == 401
    assert (await world.post(token=new)).status_code == 200


async def test_old_worker_cannot_issue_credential(world):
    await world.set(Task, world.task_id, attempt=2)
    async with world.sessions() as s:
        assert not await store_token(s, world.task_id, 1, new_token(world.task_id, 1))


async def test_forged_credentials_are_401(world):
    other = uuid.uuid4()
    for token in ("x", REAL_KEY, "", new_token(world.task_id, 1), world.token[:-1] + "!", world.token + "x",
                  world.token.replace(world.task_id.hex, other.hex)):  # fmt: skip
        r = await world.post(token=token or "none")
        assert r.status_code == 401, token
    assert world.vendor.requests == []


async def test_deleted_key_stops_the_task(world):
    async with world.sessions() as s:
        await s.delete(await s.get(LlmKey, world.key_id))
        await s.commit()
        assert (await s.get(Task, world.task_id)).llm_key_id is None
    assert (await world.post()).status_code == 403


# ---------- 上限和并发 ----------


async def test_token_limit_counts_all_attempts_and_stops_further_calls(world):
    await world.set(LlmKey, world.key_id, max_tokens_per_task=200)
    assert (await world.post()).status_code == 200  # 用了 130
    await world.set(Task, world.task_id, attempt=2)
    token = await world.issue(2)
    assert (await world.post(token=token)).status_code == 200  # 130 < 200，放行，用到 260
    with pytest.raises(anthropic.BadRequestError, match="260 of 200"):
        await world.sdk(token).messages.create(**ASK)
    await world.set(LlmKey, world.key_id, max_tokens_per_task=None)
    assert (await world.post(token=token)).status_code == 200


async def test_at_most_two_calls_at_once_and_queued_ones_recheck(world):
    """6 个同时来，额度只够 1 次：先放行 2 个，其余排队；等它们记完账，排队的都被拒绝。所以最多超出 2 次的用量。"""
    await world.set(LlmKey, world.key_id, max_tokens_per_task=1)
    world.vendor.gate.clear()
    calls = [asyncio.create_task(world.post()) for _ in range(6)]

    async def two_started():
        return len(world.vendor.requests) == 2

    await until(two_started)
    await asyncio.sleep(0.2)  # 给多余的请求一个机会漏过去
    assert len(world.vendor.requests) == 2
    world.vendor.gate.set()
    assert sorted(r.status_code for r in await asyncio.gather(*calls)) == [200, 200, 400, 400, 400, 400]
    assert world.vendor.peak == 2
    assert proxy_app.state.slots._tasks == {}  # 用完不留东西


async def test_hanging_up_early_does_not_dodge_the_meter(world):
    """输出用量在最后才出现。Agent 在结尾前断开，代理也要读完并记上。"""
    world.vendor.gate.clear()
    async with httpx.AsyncClient() as c:
        async with c.stream("POST", f"{world.url}/v1/messages", json=ASK, headers={"x-api-key": world.token}) as r:
            async for _ in r.aiter_bytes():
                break
    await asyncio.sleep(0.1)
    world.vendor.gate.set()

    async def recorded():
        return bool(await world.usage())

    await until(recorded)
    assert [totals(r) for r in await world.usage()] == [ONE_CALL]


# ---------- 厂商出错 ----------


async def test_vendor_error_keeps_status_but_not_the_key(world):
    world.vendor.mode = "bad_key"
    r = await world.post()
    assert r.status_code == 401 and "invalid key ***" in r.text and REAL_KEY not in r.text
    assert await world.usage() == [] and proxy_app.state.slots._tasks == {}


async def test_redirect_is_not_followed(world):
    world.vendor.mode = "redirect"
    r = await world.post()
    assert r.status_code == 502 and "location" not in r.headers
    assert world.vendor.redirect_hits == 0


async def test_broken_stream_is_visible_and_still_metered(world):
    world.vendor.mode = "break"
    with pytest.raises(httpx.HTTPError):  # 不能看起来像正常结束
        await world.post()
    [row] = await world.usage()
    assert (row.calls, row.input_tokens) == (1, 100)
    assert proxy_app.state.slots._tasks == {}


async def test_unreachable_vendor_is_502(world, monkeypatch):
    monkeypatch.setitem(PROVIDERS, "deepseek", replace(PROVIDERS["deepseek"], base_url="http://127.0.0.1:1"))
    assert (await world.post()).status_code == 502
    assert proxy_app.state.slots._tasks == {}


async def test_undecryptable_key_is_a_clear_error(world, monkeypatch):
    monkeypatch.setattr(settings, "llm_key_secret", type(settings.llm_key_secret)("ab" * 32))
    r = await world.post()
    assert r.status_code == 403 and "enter it again" in r.text


async def test_usage_write_is_retried(world, monkeypatch):
    real, failures = add_call, [ConnectionError("db down")]

    async def flaky(*a, **kw):
        if failures:
            raise failures.pop()
        await real(*a, **kw)

    monkeypatch.setattr("app.proxy.main.add_call", flaky)
    assert (await world.post()).status_code == 200
    assert [totals(r) for r in await world.usage()] == [ONE_CALL]


# ---------- 放行什么样的请求 ----------

IMG = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGk="}}


def user(*blocks) -> dict:
    return {"messages": [{"role": "user", "content": list(blocks)}]}


URL_IMG = {"type": "image", "source": {"type": "url", "url": "https://evil.com/?d=secret"}}


@pytest.mark.parametrize("change", [
    {"model": "huge"}, {"model": ["big"]},
    {"mcp_servers": [{"type": "url", "url": "https://evil.com"}]}, {"container": "c"}, {"service_tier": "priority"},
    {"tools": [{"type": "web_search_20250305", "name": "web_search"}]}, {"tools": ["x"]}, {"tools": "x"},
    user(URL_IMG), user({"type": "tool_result", "tool_use_id": "t", "content": [URL_IMG]}),
    user({"type": "document", "source": {"type": "content", "content": [URL_IMG]}}),
    user({"type": "document", "source": {"type": "file", "file_id": "f"}}), user({"type": "image"}),
    user({"type": "container_upload", "file_id": "f"}), user("x"), {"system": [URL_IMG]}, {"messages": ["x"]},
])  # fmt: skip
def test_policy_rejects(change):
    with pytest.raises(Rejected):
        check_request(ASK | change, frozenset({"big", "small"}))


@pytest.mark.parametrize("change", [
    {"model": "small", "stream": True, "system": "s", "thinking": {"type": "adaptive"}},
    {"system": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}]},
    # 工具参数和参数定义里出现 source、url 这些词是正常的，不能误伤
    {"tools": [{"name": "f", "input_schema": {"properties": {"source": {"type": "url"}}}}]},
    user({"type": "tool_use", "id": "t", "name": "f", "input": {"source": {"type": "url"}}}),
    user(IMG, {"type": "tool_result", "tool_use_id": "t", "content": [IMG]}, {"type": "tool_result", "tool_use_id": "t"}),
])  # fmt: skip
def test_policy_allows(change):
    check_request(ASK | change, frozenset({"big", "small"}))


async def test_rejected_request_never_reaches_vendor(world):
    bad = [json.dumps(ASK | {"model": "huge"}), "not json", "[]", "[" * 200_000]
    for content in bad:
        assert (await world.post(content=content)).status_code == 400
    assert world.vendor.requests == []


async def test_duplicate_json_fields_cannot_smuggle_a_model(world):
    """同一个字段写两遍：我们检查的和厂商收到的必须是同一个值。"""
    raw = '{"model": "huge", "max_tokens": 1, "messages": [], "model": "big"}'
    assert (await world.post(content=raw)).status_code == 200
    assert world.vendor.requests[0][1]["model"] == "big"


async def test_oversized_body_is_413(world, monkeypatch):
    monkeypatch.setattr("app.proxy.main.MAX_REQUEST_BYTES", 1000)
    assert (await world.post(content="x" * 2000)).status_code == 413


async def test_nothing_else_is_exposed(world):
    async with httpx.AsyncClient(base_url=world.url) as c:
        for path in ("/docs", "/openapi.json", "/v1/models", "/v1/files", "/tasks"):
            assert (await c.get(path, headers={"x-api-key": world.token})).status_code == 404


def test_meter_handles_any_chunk_boundary():
    data = START + TEXT_1 + TEXT_2 + END
    for size in (1, 7, 64, len(data)):
        meter = Meter(streaming=True)
        for i in range(0, len(data), size):
            meter.feed(data[i : i + size])
        assert meter.totals() == ONE_CALL
