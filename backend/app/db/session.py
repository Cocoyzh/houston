from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from collections.abc import AsyncGenerator
from app.core.config import settings

engine = create_async_engine(url=settings.database_url)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session

def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    """给长连接接口（SSE）用：拿工厂而不是 session，每轮查询自己开一个短 session。

    不能用 Depends(get_session)：FastAPI 0.141 下它的清理代码在整个流结束后才执行，
    session 会在推流的几分钟里一直 idle in transaction，占着连接池，还挡住 VACUUM
    （experiments/s3d1/disconnect_demo.py、pool_demo.py）。做成依赖是为了测试能换成测试库。
    """
    return SessionLocal
