"""LLM 用量的写入和按天汇总（S5-D5）。"""

import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.usage_record import UsageRecord


@dataclass(frozen=True)
class UsageTotals:
    """某个 attempt 里某个模型到目前为止的累计值。四类 token 互不重叠。"""

    calls: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0


# 一条语句做三件事：从 tasks 取归属、从 model_prices 抄单价、写入或更新累计值。
#
# 两种写法只差最后怎么合并（_RECORD 取最大值，_ADD 相加）。
# GREATEST：Rove 上报的是累计值，只留最大的。重复、乱序、断连后重做，结果都一样（幂等）。
# DO UPDATE 里没有单价：第一次插入时抄下来，之后这一行不再受调价影响。
# LEFT JOIN：没有这个模型的价格也要记 token，单价和成本为 NULL；不能因为没价格就把用量丢了。
#
# 故意不带 fencing（对比 events.append_event、checkpoints）：那些写的是"任务现在怎样"，旧 worker 没资格写；
# 这里写的是"钱已经花了"，attempt 1 被回收后才到的用量也是真的，而且它只动自己 attempt 的那一行。
_INSERT = """
    INSERT INTO usage_records (id, user_id, task_id, attempt, model,
                               calls, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens,
                               input_price, cache_read_price, cache_write_price, output_price)
    SELECT gen_random_uuid(), t.user_id, t.id, CAST(:attempt AS integer), CAST(:model AS varchar),
           CAST(:calls AS bigint), CAST(:input_tokens AS bigint), CAST(:cache_read_tokens AS bigint),
           CAST(:cache_write_tokens AS bigint), CAST(:output_tokens AS bigint),
           p.input_price, p.cache_read_price, p.cache_write_price, p.output_price
      FROM tasks t
      LEFT JOIN model_prices p ON p.model = CAST(:model AS varchar)
     WHERE t.id = :task_id
    ON CONFLICT (task_id, attempt, model) DO UPDATE SET updated_at = now(), """

_COLUMNS = ("calls", "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")
_RECORD = text(_INSERT + ", ".join(f"{c} = GREATEST(usage_records.{c}, EXCLUDED.{c})" for c in _COLUMNS))
# 代理看到的是"这一次用了多少"，所以是相加（P0）。相加不幂等：同一次调用只能写一次，由代理保证
_ADD = text(_INSERT + ", ".join(f"{c} = usage_records.{c} + EXCLUDED.{c}" for c in _COLUMNS))


async def record_usage(
    session: AsyncSession, task_id: uuid.UUID, *, attempt: int, model: str, totals: UsageTotals
) -> None:
    """记下某个 attempt 里某个模型的累计用量。不 commit，由调用方决定事务边界。"""
    await session.execute(_RECORD, {"task_id": task_id, "attempt": attempt, "model": model, **asdict(totals)})


async def add_call(
    session: AsyncSession, task_id: uuid.UUID, *, attempt: int, model: str, totals: UsageTotals
) -> None:
    """加上一次调用的用量（P0，代理用）。和 record_usage 不能用在同一个任务上，否则会算两遍。不 commit。"""
    await session.execute(_ADD, {"task_id": task_id, "attempt": attempt, "model": model, **asdict(totals)})


@dataclass(frozen=True)
class DailyUsage:
    day: date
    model: str
    calls: int
    input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int
    cost_usd: Decimal
    unpriced_calls: int


# 时间范围直接和 created_at 比较，用得上 (user_id, created_at) 索引；时区换算只出现在分组里。
# SUM 会跳过 NULL，未定价的用量会从总价里悄悄消失，所以单独数出来（unpriced_calls），由调用方展示
_DAILY = text("""
    SELECT CAST(created_at AT TIME ZONE :tz AS date) AS day,
           model,
           CAST(SUM(calls) AS bigint)              AS calls,
           CAST(SUM(input_tokens) AS bigint)       AS input_tokens,
           CAST(SUM(cache_read_tokens) AS bigint)  AS cache_read_tokens,
           CAST(SUM(cache_write_tokens) AS bigint) AS cache_write_tokens,
           CAST(SUM(output_tokens) AS bigint)      AS output_tokens,
           COALESCE(SUM(cost_usd), 0)              AS cost_usd,
           CAST(COALESCE(SUM(calls) FILTER (WHERE cost_usd IS NULL), 0) AS bigint) AS unpriced_calls
      FROM usage_records
     WHERE user_id = :user_id AND created_at >= :since AND created_at < :until
     GROUP BY 1, 2
     ORDER BY 1, 2
""")


async def daily_usage(
    session: AsyncSession, user_id: uuid.UUID, *, start: date, end: date, tz: ZoneInfo
) -> list[DailyUsage]:
    """user_id 在 [start, end] 这些天（按 tz 的日历，两头都含）里，每天每个模型的用量。"""
    # 先算出当地零点再比较。end 取"后一天的零点"而不是加 24 小时：夏令时切换那天不是 24 小时
    since = datetime.combine(start, time.min, tzinfo=tz)
    until = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz)
    rows = await session.execute(_DAILY, {"user_id": user_id, "since": since, "until": until, "tz": tz.key})
    return [DailyUsage(**r) for r in rows.mappings()]


async def task_usage(session: AsyncSession, task_id: uuid.UUID) -> Sequence[UsageRecord]:
    """一个任务的用量：每次执行、每个模型一行。不检查归属，调用方要先确认任务是当前用户的。"""
    stmt = select(UsageRecord).where(UsageRecord.task_id == task_id).order_by(UsageRecord.attempt, UsageRecord.model)
    return (await session.scalars(stmt)).all()
