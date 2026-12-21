import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger, Computed, DateTime, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint, Uuid, func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# 乘 0.000001 而不是除以 1000000：小数乘法在 NUMERIC 里是精确的。单价是 NULL 时整个结果就是 NULL（未定价）
COST_SQL = (
    "(input_tokens * input_price + cache_read_tokens * cache_read_price"
    " + cache_write_tokens * cache_write_price + output_tokens * output_price) * 0.000001"
)


class UsageRecord(Base):
    """一个 attempt 里某个模型的累计用量（S5-D5）。只能由 app/services/usage.py 的 record_usage 写。

    一行会被更新多次，但只往上涨：Rove 上报的是累计值，写入时取最大值，重复、乱序都不影响结果。
    任务总用量 = 各行相加。重派后的 attempt 是新进程，从 0 开始累计，所以 attempt 在唯一键里。
    """

    __tablename__ = "usage_records"
    __table_args__ = (
        UniqueConstraint("task_id", "attempt", "model", name="uq_usage_records_task_attempt_model"),
        Index("ix_usage_records_user_created", "user_id", "created_at"),  # 按用户、按时间段查询
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, default=uuid.uuid4, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    # 任务删了用量记录留下（按用户统计的花费不能变少），task_id 置空（P0.5）
    task_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer)
    model: Mapped[str] = mapped_column(String(100))

    calls: Mapped[int] = mapped_column(BigInteger)
    # 四类互不重叠
    input_tokens: Mapped[int] = mapped_column(BigInteger)
    cache_read_tokens: Mapped[int] = mapped_column(BigInteger)
    cache_write_tokens: Mapped[int] = mapped_column(BigInteger)
    output_tokens: Mapped[int] = mapped_column(BigInteger)

    # 单价快照（美元 / 百万 token）：插入这一行时从 model_prices 抄来，之后不再改。NULL = 当时没有这个模型的价格
    input_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    cache_read_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    cache_write_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    output_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    # 生成列：数据库自己算，token 变了它跟着变，不可能和上面的列对不上
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric, Computed(COST_SQL, persisted=True))

    # 第一次上报的时刻，按天统计以它为准：跨过零点的 attempt 整个算在开始那天
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
