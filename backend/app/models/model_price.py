from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ModelPrice(Base):
    """模型的当前单价（S5-D5），单位是美元 / 百万 token。调价直接 UPDATE 这一行。

    不留历史价格：每条用量写入时已经把单价抄走了，历史在 usage_records 里。
    model 必须和 Rove 上报的名字（即 LLM_MODEL_ID 配置的值）完全一致，查不到就是"未定价"。
    """

    __tablename__ = "model_prices"

    model: Mapped[str] = mapped_column(String(100), primary_key=True)
    input_price: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    cache_read_price: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    cache_write_price: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    output_price: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
