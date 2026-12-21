from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class DailyUsageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    day: date
    model: str
    calls: int
    input_tokens: int = Field(description="没命中缓存、也没写缓存的输入")
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int
    # JSON 里是字符串：转成数字的话，客户端会按浮点数解析，前面的精确就白做了
    cost_usd: Decimal = Field(description="估算成本，不含 unpriced_calls 那部分")
    unpriced_calls: int = Field(description="没有单价、没算进成本的调用次数；大于 0 说明成本偏低")


class UsageReport(BaseModel):
    start: date
    end: date
    tz: str
    items: list[DailyUsageRead]


class TaskUsageRead(BaseModel):
    """一个任务里，某次执行用某个模型的累计用量。"""

    model_config = ConfigDict(from_attributes=True)

    attempt: int
    model: str
    calls: int
    input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int
    cost_usd: Decimal | None = Field(description="估算成本；null = 这个模型没有单价")
