"""W1 核心接口自动化测试：提交、详情、取消状态机、游标分页与 Request-ID 追踪头。"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.models.user import User


async def create_sample_task(client: AsyncClient, **overrides: str) -> dict:
    """辅助函数：通过 API 创建一个默认任务并返回响应字典。"""
    payload = {"title": "测试任务", "prompt": "执行测试指令", **overrides}
    resp = await client.post("/tasks", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_create_and_get_task(client: AsyncClient) -> None:
    """测试 1：正常提交任务（201）后，能通过详情接口（200）查回完整信息。"""
    created = await create_sample_task(client, title="修复登录超时")
    assert created["title"] == "修复登录超时"
    assert created["status"] == "pending"

    detail_resp = await client.get(f"/tasks/{created['id']}")
    assert detail_resp.status_code == 200
    assert detail_resp.json()["id"] == created["id"]


async def test_create_task_validation_rejects_empty(client: AsyncClient) -> None:
    """测试 2：Pydantic 入参校验拒绝空标题和空 prompt（422）。"""
    resp = await client.post("/tasks", json={"title": "", "prompt": ""})
    assert resp.status_code == 422
    error_fields = {err["loc"][-1] for err in resp.json()["detail"]}
    assert error_fields == {"title", "prompt"}


async def test_get_unknown_task_returns_404(client: AsyncClient) -> None:
    """测试 3：查询不存在的 task_id 返回 404。"""
    resp = await client.get(f"/tasks/{uuid.uuid4()}")
    assert resp.status_code == 404


async def test_cancel_pending_task(client: AsyncClient) -> None:
    """测试 4：处于 pending 状态的任务可以被正常取消（pending -> cancelled）。"""
    created = await create_sample_task(client)
    resp = await client.post(f"/tasks/{created['id']}/cancel")
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"


async def test_cancel_twice_is_idempotent(client: AsyncClient) -> None:
    """测试 5：已取消的任务再次取消返回 200 和原任务（S3-D2 起幂等，之前是 409）。"""
    created = await create_sample_task(client)
    await client.post(f"/tasks/{created['id']}/cancel")

    second_resp = await client.post(f"/tasks/{created['id']}/cancel")
    assert second_resp.status_code == 200
    assert second_resp.json()["status"] == "cancelled"


async def _seed_task(db_session: AsyncSession, status: TaskStatus) -> Task:
    db_session.add(User(id=settings.dev_user_id, username="dev"))
    await db_session.flush()
    task = Task(title="t", prompt="p", status=status, attempt=1, user_id=settings.dev_user_id)
    db_session.add(task)
    await db_session.commit()
    return task


async def _event_types(db_session: AsyncSession, task_id: uuid.UUID) -> list[str]:
    rows = await db_session.scalars(
        select(TaskEvent.type).where(TaskEvent.task_id == task_id).order_by(TaskEvent.seq)
    )
    return list(rows)


async def test_cancel_running_task_requests_cancel(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """测试 6：取消 running 任务只写意图（S3-D2）：202，状态仍是 running，标记为 true，记一条事件。

    重复请求同样 202（幂等），但事件不重复记。
    """
    task = await _seed_task(db_session, TaskStatus.RUNNING)

    resp = await client.post(f"/tasks/{task.id}/cancel")
    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "running", "API 不能替 worker 写 cancelled：容器还在跑"
    assert body["cancel_requested"] is True

    again = await client.post(f"/tasks/{task.id}/cancel")
    assert again.status_code == 202
    assert await _event_types(db_session, task.id) == ["cancel_requested"]


@pytest.mark.parametrize("terminal", [TaskStatus.SUCCEEDED, TaskStatus.FAILED])
async def test_cancel_finished_task_returns_409(
    client: AsyncClient, db_session: AsyncSession, terminal: TaskStatus
) -> None:
    """测试 6b：已经成功或失败的任务不能取消，也不会被打上取消标记。"""
    task = await _seed_task(db_session, terminal)

    resp = await client.post(f"/tasks/{task.id}/cancel")
    assert resp.status_code == 409
    await db_session.refresh(task)
    assert task.cancel_requested is False


async def test_cancel_unknown_task_returns_404(client: AsyncClient) -> None:
    resp = await client.post(f"/tasks/{uuid.uuid4()}/cancel")
    assert resp.status_code == 404


async def test_cursor_pagination_no_gap_no_dup(client: AsyncClient, monkeypatch) -> None:
    """测试 7：游标分页连续翻页，验证数据不重不漏，且非法游标返回 400。"""
    monkeypatch.setattr(settings, "submit_limit_per_minute", 1000)  # 这里要连续提交很多个，和限流无关
    for i in range(15):
        await create_sample_task(client, title=f"分页任务 #{i}")

    seen_ids: list[str] = []
    cursor: str | None = None

    while True:
        params: dict[str, str | int] = {"limit": 4}
        if cursor is not None:
            params["before"] = cursor

        resp = await client.get("/tasks", params=params)
        assert resp.status_code == 200
        page = resp.json()
        seen_ids.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break

    # 断言总数是 15 且去重后也是 15（不重不漏）
    assert len(seen_ids) == 15
    assert len(set(seen_ids)) == 15

    # 非法游标应返回 400
    bad_resp = await client.get("/tasks", params={"before": "invalid-base64-cursor"})
    assert bad_resp.status_code == 400


async def test_request_id_header_generated_and_echoed(client: AsyncClient) -> None:
    """测试 8：验证中间件自动生成 X-Request-ID 以及原样透传客户端传入的 X-Request-ID。"""
    # 1. 不传 X-Request-ID，响应头应自动生成 32 位 hex
    resp1 = await client.get("/health")
    assert resp1.status_code == 200
    assert "x-request-id" in resp1.headers
    assert len(resp1.headers["x-request-id"]) == 32

    # 2. 客户端主动传入 X-Request-ID，响应头应原样透传
    resp2 = await client.get("/health", headers={"X-Request-ID": "trace-w1d5-001"})
    assert resp2.status_code == 200
    assert resp2.headers["x-request-id"] == "trace-w1d5-001"


async def test_rename_task_and_validation(client: AsyncClient, db_session: AsyncSession) -> None:
    """重命名：去首尾空白、允许运行中和已归档任务、拒绝纯空白和他人任务。"""
    created = await create_sample_task(client, title="原标题")

    resp = await client.patch(f"/tasks/{created['id']}", json={"title": "  新标题  "})
    assert resp.status_code == 200
    assert resp.json()["title"] == "新标题"

    # 纯空白返回 422
    blank = await client.patch(f"/tasks/{created['id']}", json={"title": "   "})
    assert blank.status_code == 422

    # 不存在的任务返回 404
    missing = await client.patch(f"/tasks/{uuid.uuid4()}", json={"title": "任意"})
    assert missing.status_code == 404

    # 他人的任务返回 404 且不会被修改
    other_user = User(id=uuid.uuid4(), username="other")
    db_session.add(other_user)
    await db_session.flush()
    other_task = Task(title="别人的任务", prompt="p", status=TaskStatus.RUNNING, attempt=1, user_id=other_user.id)
    db_session.add(other_task)
    await db_session.commit()

    forbidden = await client.patch(f"/tasks/{other_task.id}", json={"title": "越权修改"})
    assert forbidden.status_code == 404
    await db_session.refresh(other_task)
    assert other_task.title == "别人的任务"

    # 运行中与已归档的自己任务都允许改名
    running_task = Task(title="运行中", prompt="p", status=TaskStatus.RUNNING, attempt=1, user_id=settings.dev_user_id)
    db_session.add(running_task)
    await db_session.commit()
    ok_run = await client.patch(f"/tasks/{running_task.id}", json={"title": "运行中已改名"})
    assert ok_run.status_code == 200
    assert ok_run.json()["title"] == "运行中已改名"
