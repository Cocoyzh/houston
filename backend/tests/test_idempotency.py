"""S1-D5 幂等提交：UNIQUE(user_id, idempotency_key) + ON CONFLICT DO NOTHING。

并发测试用 asyncio.gather 发请求：每个请求经 override_get_session 拿到独立的 session 和连接，
在等待数据库 I/O 时交错执行，是真并发（D5 开课前用同样的方法复现过 dev 用户的竞态）。
"""

import asyncio
import uuid

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import Task
from app.models.user import User

N = 10
PAYLOAD = {"title": "幂等测试", "prompt": "x"}


async def count_tasks(db_session: AsyncSession, key: str | None = None) -> int:
    stmt = select(func.count()).select_from(Task)
    if key is not None:
        stmt = stmt.where(Task.idempotency_key == key)
    return await db_session.scalar(stmt)


async def test_concurrent_same_key_creates_exactly_one(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """N 个并发同 key 请求 → 恰好 1 个 201，其余 200，id 全部相同，表里只有 1 行。"""
    key = "concurrent-key"
    responses = await asyncio.gather(
        *[client.post("/tasks", json=PAYLOAD, headers={"Idempotency-Key": key}) for _ in range(N)]
    )

    codes = sorted(r.status_code for r in responses)
    assert codes == [200] * (N - 1) + [201], [r.text for r in responses]
    assert len({r.json()["id"] for r in responses}) == 1
    assert await count_tasks(db_session, key) == 1


async def test_sequential_retry_returns_same_task(client: AsyncClient) -> None:
    """模拟响应丢失后的重试：同 key 第二次提交返回 200 和同一个任务。"""
    headers = {"Idempotency-Key": "retry-key"}
    first = await client.post("/tasks", json=PAYLOAD, headers=headers)
    second = await client.post("/tasks", json=PAYLOAD, headers=headers)

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]


async def test_without_key_is_not_deduplicated(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """不带 key 的请求不去重：key 为 NULL，NULL 在 UNIQUE 里互不相等。"""
    first = await client.post("/tasks", json=PAYLOAD)
    second = await client.post("/tasks", json=PAYLOAD)

    assert first.status_code == second.status_code == 201
    assert first.json()["id"] != second.json()["id"]
    assert await count_tasks(db_session) == 2


async def test_concurrent_first_submit_on_empty_db(client: AsyncClient) -> None:
    """回归：空库并发首次提交。旧实现先 get 再 add dev 用户，输家撞主键返回 500。"""
    responses = await asyncio.gather(*[client.post("/tasks", json=PAYLOAD) for _ in range(N)])

    assert [r.status_code for r in responses] == [201] * N, [r.text for r in responses]


async def test_same_key_is_scoped_per_user(client: AsyncClient, db_session: AsyncSession) -> None:
    """key 的作用域是用户：别人用过同一个 key，不影响我新建，也拿不到别人的任务。"""
    key = "shared-key"
    other = User(id=uuid.uuid4(), username="other")
    db_session.add(other)
    await db_session.flush()  # 先插用户，满足 tasks.user_id 外键
    others_task = Task(user_id=other.id, title="别人的任务", prompt="x", idempotency_key=key)
    db_session.add(others_task)
    await db_session.commit()

    resp = await client.post("/tasks", json=PAYLOAD, headers={"Idempotency-Key": key})

    assert resp.status_code == 201
    assert resp.json()["id"] != str(others_task.id)


async def test_key_length_is_validated(client: AsyncClient) -> None:
    """key 长度 1–255：空串和超长都在入口拒绝，不进数据库。"""
    for bad in ("", "k" * 256):
        resp = await client.post("/tasks", json=PAYLOAD, headers={"Idempotency-Key": bad})
        assert resp.status_code == 422, bad
