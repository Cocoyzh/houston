"""S5-D5 用量计量。验收：
  ① 重派后两个 attempt 的用量都在，重复和乱序的上报不多算
  ② 调价不改变已有记录的成本
  ③ A 查不到 B 的用量
"""

import asyncio
import random
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.security import create_access_token
from app.models.model_price import ModelPrice
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.models.usage_record import UsageRecord
from app.models.user import User
from app.services import claiming
from app.services.events import FencedOut
from app.services.usage import _DAILY, UsageTotals, record_usage
from app.worker.context import emit_factory, usage_factory
from app.worker.executors.rove import RoveExecutor
from app.worker.task import EXECUTORS, execute_task
from tests.executors.test_rove_executor import FAKE_ROVE, make
from tests.worker_patch import patch_worker


@pytest.fixture
def factory(engine, monkeypatch):
    sm = async_sessionmaker(engine, expire_on_commit=False)
    patch_worker(monkeypatch, "SessionLocal", sm)
    monkeypatch.setattr(settings, "cancel_poll_interval", 0.05)
    return sm


async def _task(db, username="alice", **kw) -> Task:
    user = await db.scalar(select(User).where(User.username == username))
    if user is None:
        user = User(username=username)
        db.add(user)
        await db.flush()
    task = Task(title="t", prompt="p", user_id=user.id, **kw)
    db.add(task)
    await db.commit()
    return task


def _price(model="m", input_price="3", cache_read="0.3", cache_write="3.75", output="15") -> ModelPrice:
    return ModelPrice(model=model, input_price=Decimal(input_price), cache_read_price=Decimal(cache_read),
                      cache_write_price=Decimal(cache_write), output_price=Decimal(output))


async def _record(db, task, n, attempt=1, model="m"):
    await record_usage(db, task.id, attempt=attempt, model=model, totals=UsageTotals(calls=1, input_tokens=n))
    await db.commit()


async def _rows(db) -> list[UsageRecord]:
    return list(await db.scalars(select(UsageRecord).order_by(UsageRecord.attempt, UsageRecord.model)
                                 .execution_options(populate_existing=True)))


# ---------- 写入 ----------


async def test_duplicate_and_late_reports_keep_the_maximum(db_session):
    """课上那道题：800，重复的 800，迟到的 500，新的 1000 → 1000。"""
    task = await _task(db_session)
    seen = []
    for n in (800, 800, 500, 1000):
        await _record(db_session, task, n)
        (row,) = await _rows(db_session)
        seen.append(row.input_tokens)
    assert seen == [800, 800, 800, 1000]


async def test_concurrent_reports_in_random_order(factory, db_session):
    """包括第一次插入的竞争：20 个连接同时写一行还不存在的记录，不报唯一冲突，也不丢最大值。"""
    task = await _task(db_session)
    record = usage_factory(task.id, 1)
    values = list(range(1, 21))
    random.shuffle(values)
    await asyncio.gather(*(record("m", UsageTotals(calls=n, output_tokens=n)) for n in values))
    (row,) = await _rows(db_session)
    assert (row.calls, row.output_tokens) == (20, 20)


async def test_attempts_and_models_are_separate_rows(db_session):
    task = await _task(db_session)
    await _record(db_session, task, 1000, attempt=1)
    await _record(db_session, task, 600, attempt=2)
    await _record(db_session, task, 50, attempt=2, model="cheap")
    assert [(r.attempt, r.model, r.input_tokens) for r in await _rows(db_session)] == [
        (1, "m", 1000), (2, "cheap", 50), (2, "m", 600)]


async def test_cost_prices_each_token_kind_exactly(db_session):
    db_session.add(_price())
    task = await _task(db_session)
    await record_usage(db_session, task.id, attempt=1, model="m", totals=UsageTotals(
        calls=1, input_tokens=1, cache_read_tokens=1, cache_write_tokens=1, output_tokens=1))
    await db_session.commit()
    (row,) = await _rows(db_session)
    assert row.cost_usd == Decimal("0.00002205")  # (3 + 0.3 + 3.75 + 15) / 1e6，一位都不能差


async def test_price_change_does_not_touch_existing_records(db_session):
    db_session.add(_price(input_price="3"))
    task = await _task(db_session)
    await _record(db_session, task, 1_000_000, attempt=1)
    await db_session.execute(update(ModelPrice).values(input_price=Decimal("2")))
    await db_session.commit()

    assert (await _rows(db_session))[0].cost_usd == Decimal("3")
    await _record(db_session, task, 2_000_000, attempt=1)   # 同一行继续涨：仍按第一次的单价
    await _record(db_session, task, 1_000_000, attempt=2)   # 新的一行：按新单价
    assert [r.cost_usd for r in await _rows(db_session)] == [Decimal("6"), Decimal("2")]


async def test_unknown_model_keeps_tokens_with_null_cost(db_session):
    task = await _task(db_session)
    await _record(db_session, task, 500)
    (row,) = await _rows(db_session)
    assert (row.input_tokens, row.input_price, row.cost_usd) == (500, None, None)


async def test_usage_of_a_fenced_out_attempt_still_counts(factory, db_session):
    """旧 worker 不能再写事件，但它花掉的钱是真的，要记在它自己的 attempt 上。"""
    task = await _task(db_session, status=TaskStatus.RUNNING, attempt=2)
    with pytest.raises(FencedOut):
        await emit_factory(task.id, 1)("log", "late")
    await usage_factory(task.id, 1)("m", UsageTotals(calls=1, input_tokens=700))
    assert [(r.attempt, r.input_tokens) for r in await _rows(db_session)] == [(1, 700)]


# ---------- 执行器 ----------


async def test_crash_and_redispatch_counts_both_attempts(factory, monkeypatch, tmp_path):
    """attempt 1 报到 1000 后被杀，attempt 2 从 0 报到 600：总共 1600，重复和迟到的上报不影响。"""
    monkeypatch.setitem(EXECUTORS, RoveExecutor.name,
                        RoveExecutor([sys.executable, str(FAKE_ROVE), "metered"], tmp_path, kill_grace=1))
    async with factory() as db:
        db.add(_price())
        await _task(db, executor_type="rove")
        first = await claiming.claim(db, "worker-a", strategy="skip_locked")

    runner = asyncio.create_task(execute_task(first, "worker-a"))
    async with asyncio.timeout(10), factory() as db:
        while not await db.scalar(select(func.count()).where(TaskEvent.message == "reported")):
            await asyncio.sleep(0.05)
    runner.cancel()  # 模拟 worker 崩溃：不写终态
    await asyncio.wait({runner})

    async with factory() as db:
        await db.execute(update(Task).values(lease_expires_at=func.now() - timedelta(seconds=1)))
        await db.commit()
        await claiming.reap_expired(db)
        second = await claiming.claim(db, "worker-b", strategy="skip_locked")
    await asyncio.wait_for(execute_task(second, "worker-b"), 15)

    async with factory() as db:
        assert (await db.get(Task, first.id)).status == TaskStatus.SUCCEEDED
        assert [(r.attempt, r.input_tokens) for r in await _rows(db)] == [(1, 1000), (2, 600)]
        assert await db.scalar(select(func.sum(UsageRecord.cost_usd))) == Decimal("0.0048")


async def test_malformed_usage_is_rejected_without_failing_the_task(tmp_path):
    ex, ctx, rec, _ = make(tmp_path, "bad_usage")
    recorded = []

    async def record(model, totals):
        recorded.append((model, totals))

    ctx.record_usage = record
    result = await asyncio.wait_for(ex.run(ctx), 10)
    payloads = [p for t, _, p in rec.events if t == "llm_call"]
    assert result.success and recorded == []
    assert len(payloads) == 8 and all(p["recorded"] is False and p["not_recorded_reason"] for p in payloads)


async def test_usage_write_failure_does_not_fail_the_task(tmp_path):
    ex, ctx, rec, _ = make(tmp_path, "metered")

    async def broken(model, totals):
        raise RuntimeError("boom")

    ctx.record_usage = broken
    assert (await asyncio.wait_for(ex.run(ctx), 10)).success
    assert all(p["recorded"] is False for t, _, p in rec.events if t == "llm_call")


# ---------- 查询 ----------


def _auth(user_id) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


async def _at(db, task, when: datetime, n: int, attempt: int, model="m"):
    await _record(db, task, n, attempt=attempt, model=model)
    await db.execute(update(UsageRecord).where(UsageRecord.task_id == task.id, UsageRecord.attempt == attempt)
                     .values(created_at=when))
    await db.commit()


async def test_days_follow_the_requested_time_zone(anon_client, db_session):
    """UTC 12-18 23:00 在新加坡是 12-19 07:00。边界两侧各放一条，左闭右开不重不漏。"""
    db_session.add(_price())
    task = await _task(db_session)
    await _at(db_session, task, datetime(2026, 12, 18, 15, 59, 59, tzinfo=UTC), 1, attempt=1)   # 新加坡 18 日 23:59:59
    await _at(db_session, task, datetime(2026, 12, 18, 16, 0, tzinfo=UTC), 10, attempt=2)       # 新加坡 19 日 00:00
    await _at(db_session, task, datetime(2026, 12, 18, 23, 0, tzinfo=UTC), 100, attempt=3)      # 新加坡 19 日 07:00
    await _at(db_session, task, datetime(2026, 12, 19, 16, 0, tzinfo=UTC), 1000, attempt=4)     # 新加坡 20 日 00:00

    async def days(tz, start, end):
        r = await anon_client.get("/usage/daily", params={"tz": tz, "start": start, "end": end},
                                  headers=_auth(task.user_id))
        assert r.status_code == 200
        return {i["day"]: i["input_tokens"] for i in r.json()["items"]}

    assert await days("Asia/Singapore", "2026-12-19", "2026-12-19") == {"2026-12-19": 110}
    assert await days("Asia/Singapore", "2026-12-18", "2026-12-20") == {
        "2026-12-18": 1, "2026-12-19": 110, "2026-12-20": 1000}
    assert await days("UTC", "2026-12-18", "2026-12-19") == {"2026-12-18": 111, "2026-12-19": 1000}


async def test_only_own_usage_is_visible(anon_client, db_session):
    alice, bob = await _task(db_session, "alice"), await _task(db_session, "bob")
    await _record(db_session, alice, 111)
    await _record(db_session, bob, 222)
    for me, expected in ((alice, 111), (bob, 222)):
        # 硬塞别人的 user_id 也没用：接口不认这个参数
        r = await anon_client.get("/usage/daily", params={"user_id": str(alice.user_id)}, headers=_auth(me.user_id))
        assert [i["input_tokens"] for i in r.json()["items"]] == [expected]
    assert (await anon_client.get("/usage/daily")).status_code == 401


async def test_unpriced_usage_is_reported_not_hidden(anon_client, db_session):
    db_session.add(_price("m"))
    task = await _task(db_session)
    await _record(db_session, task, 1_000_000, model="m")
    await _record(db_session, task, 1_000_000, model="unknown")
    items = (await anon_client.get("/usage/daily", headers=_auth(task.user_id))).json()["items"]
    by_model = {i["model"]: (Decimal(i["cost_usd"]), i["unpriced_calls"]) for i in items}
    assert by_model == {"m": (Decimal("3"), 0), "unknown": (Decimal("0"), 1)}
    assert all(isinstance(i["cost_usd"], str) for i in items)  # 不能变成 JSON 数字


@pytest.mark.parametrize("params", [
    {"tz": "Mars/Olympus"},
    {"start": "2026-12-02", "end": "2026-12-01"},
    {"start": "2020-01-01", "end": "2026-12-01"},
    {"end": "9999-12-31"},
    {"end": "0001-01-01"},
    {"start": "0001-01-01", "end": "0001-01-01", "tz": "Asia/Singapore"},
])
async def test_bad_ranges_are_422(anon_client, db_session, params):
    task = await _task(db_session)
    r = await anon_client.get("/usage/daily", params=params, headers=_auth(task.user_id))
    assert r.status_code == 422


async def test_daily_query_can_use_the_user_time_index(db_session):
    """时区换算写进 WHERE 的话，索引只能用到 user_id。对真正的查询做 EXPLAIN，看时间条件也在 Index Cond 里。"""
    await db_session.execute(text("SET LOCAL enable_seqscan = off"))  # 表是空的，不禁掉的话一定选顺序扫描
    now = datetime.now(UTC)
    plan = list(await db_session.scalars(text("EXPLAIN " + _DAILY.text), {
        "user_id": settings.dev_user_id, "since": now - timedelta(days=1), "until": now, "tz": "Asia/Singapore"}))
    cond = next(line for line in plan if "Index Cond" in line)
    assert "user_id" in cond and "created_at >=" in cond and "created_at <" in cond


async def test_task_usage_lists_each_attempt_and_marks_unpriced(anon_client, db_session):
    """每次执行、每个模型一行；没有单价的成本是 null，不是 0。别人的任务由 test_ownership 的矩阵覆盖。"""
    db_session.add(_price())
    task, other = await _task(db_session), await _task(db_session)
    await _record(db_session, task, 1_000_000, attempt=2)
    await _record(db_session, task, 500, attempt=1, model="no-price")
    await _record(db_session, other, 7)
    rows = (await anon_client.get(f"/tasks/{task.id}/usage", headers=_auth(task.user_id))).json()
    assert [(r["attempt"], r["model"], r["input_tokens"]) for r in rows] == [(1, "no-price", 500), (2, "m", 1_000_000)]
    assert rows[0]["cost_usd"] is None and Decimal(rows[1]["cost_usd"]) == 3
