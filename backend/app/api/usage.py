"""用量查询（S5-D5）。"""

from datetime import date, datetime, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo, available_timezones

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser
from app.db.session import get_session
from app.schemas.usage import DailyUsageRead, UsageReport
from app.services.usage import daily_usage

router = APIRouter(prefix="/usage", tags=["usage"])

MAX_DAYS = 366
# 限定年份：0001-01-01 这类日期换成别的时区会越过日期类型的边界，查询直接报错（500）
DateParam = Annotated[date | None, Query(ge=date(2000, 1, 1), le=date(2999, 12, 31))]


@router.get("/daily", response_model=UsageReport)
async def get_daily_usage(
    user: CurrentUser,
    session: AsyncSession = Depends(get_session),
    start: DateParam = None,
    end: DateParam = None,
    tz: Annotated[str, Query(description="IANA 时区名，决定一天从几点开始")] = "UTC",
):
    """当前用户每天、每个模型的用量和估算成本。没有用量的日子不返回。

    start、end 两头都含。end 默认是 tz 时区的今天，start 默认是 end 往前 29 天（共 30 天）。

    只能查自己的：接口不接受 user_id 参数，归属只来自凭证，没有可以越权的入口。
    """
    if tz not in available_timezones():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"unknown time zone: {tz}")
    zone = ZoneInfo(tz)
    end = end or datetime.now(zone).date()
    start = start or end - timedelta(days=29)
    if not 0 <= (end - start).days < MAX_DAYS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"range must be 1 to {MAX_DAYS} days")
    rows = await daily_usage(session, user.id, start=start, end=end, tz=zone)
    return UsageReport(start=start, end=end, tz=tz, items=[DailyUsageRead.model_validate(r) for r in rows])
