"""批量灌数据脚本：`uv run python scripts/seed.py -n 50000`

用途：为深分页与执行计划（EXPLAIN ANALYZE）对比实验提供足量历史数据。
设计要点：
1. 状态分布模拟真实业务（大多数为终态，少量为 pending/running）；
2. created_at 随机打散在过去 30 天内；
3. 采用 SQLAlchemy Core 层的批量 insert + 分批写入，避免逐个 add ORM 对象导致内存与耗时爆炸。
"""

import argparse
import asyncio
import random
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

# 确保直接运行 python scripts/seed.py 时能导入 app 包
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import insert

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.task import Task, TaskStatus
from app.models.user import User

# 模拟真实状态分布：55% 成功，15% 失败，10% 取消，15% 排队中，5% 运行中
STATUS_POOL = (
    [TaskStatus.SUCCEEDED] * 55
    + [TaskStatus.FAILED] * 15
    + [TaskStatus.CANCELLED] * 10
    + [TaskStatus.PENDING] * 15
    + [TaskStatus.RUNNING] * 5
)

TITLES = [
    "修复登录超时",
    "重构数据库连接池",
    "补充单元测试",
    "优化查询性能",
    "接入支付回调",
    "修复分页边界",
    "升级依赖版本",
    "清理废弃接口",
]

BATCH_SIZE = 5000


async def seed(n: int) -> None:
    async with SessionLocal() as session:
        # 确保 dev_user 存在
        user = await session.get(User, settings.dev_user_id)
        if user is None:
            user = User(id=settings.dev_user_id, username="dev")
            session.add(user)
            await session.flush()

        now = datetime.now(UTC)
        total_inserted = 0

        for start in range(0, n, BATCH_SIZE):
            batch_count = min(BATCH_SIZE, n - start)
            rows = []
            for i in range(start, start + batch_count):
                status = random.choice(STATUS_POOL)
                created = now - timedelta(
                    seconds=random.randint(0, 60 * 60 * 24 * 30)
                )
                rows.append(
                    {
                        "id": uuid.uuid4(),
                        "user_id": settings.dev_user_id,
                        "title": f"{random.choice(TITLES)} #{i}",
                        "prompt": "seed 脚本生成的历史测试任务",
                        "status": status,
                        "created_at": created,
                        "updated_at": created,
                    }
                )
            await session.execute(insert(Task), rows)
            total_inserted += batch_count

        await session.commit()
        print(f"Successfully seeded {total_inserted} tasks for dev_user ({settings.dev_user_id})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Seed tasks for pagination benchmark")
    parser.add_argument("-n", type=int, default=500, help="Number of tasks to insert")
    args = parser.parse_args()
    asyncio.run(seed(args.n))
