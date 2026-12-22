"""S5-D2 越权矩阵：谁（主人 / 已登录的外人 / 匿名）× 哪个接口 × 任务处于什么状态。

外人必须得到 404，而且和"任务不存在"的响应逐字相同：403 或不同的报错文字都会泄露"这个 ID 真的存在"。
身份走真实鉴权（JWT），不用 conftest 里跳过鉴权的 client。
"""

import asyncio
import uuid
from dataclasses import dataclass

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import create_access_token
from app.main import app
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.models.task_turn import TaskTurn
from app.models.usage_record import UsageRecord
from app.models.user import User
from app.services.artifacts import ArtifactName, artifact_path

SECRET = "alice-的机密"

# 从 OpenAPI 列出所有带 {task_id} 的接口：以后新加的接口自动进入矩阵，忘了归属检查会直接失败
TASK_ROUTES = [
    (method.upper(), path)
    for path, methods in app.openapi()["paths"].items()
    if "{task_id}" in path
    for method in methods
]

# (状态, 是否已请求取消)。每种都要测：取消接口对不同状态走不同分支，只测 pending 会漏掉兜底查询那条路
STATES = [
    (TaskStatus.PENDING, False),
    (TaskStatus.RUNNING, False),
    (TaskStatus.RUNNING, True),
    (TaskStatus.SUCCEEDED, False),
    (TaskStatus.FAILED, False),
    (TaskStatus.CANCELLED, False),
    (TaskStatus.DEAD, False),
]


def auth(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user.id)}"}


@dataclass
class World:
    alice: User
    bob: User
    db: AsyncSession

    async def task(self, status: TaskStatus, cancel_requested: bool = False) -> Task:
        """Alice 的一个任务，标题、事件、产物里都带着机密。"""
        task = Task(title=SECRET, prompt=SECRET, user_id=self.alice.id, status=status,
                    cancel_requested=cancel_requested, attempt=1, event_seq=1)
        self.db.add(task)
        await self.db.flush()
        self.db.add(TaskEvent(task_id=task.id, attempt=1, seq=1, type="log", message=SECRET))
        self.db.add(TaskTurn(task_id=task.id, turn=1, prompt=SECRET, first_attempt=1))
        self.db.add(UsageRecord(user_id=self.alice.id, task_id=task.id, attempt=1, model=SECRET, calls=1,
                                input_tokens=1, cache_read_tokens=0, cache_write_tokens=0, output_tokens=1))
        await self.db.commit()
        path = artifact_path(settings.workspace_root, task.id, 1, ArtifactName.PATCH)
        path.parent.mkdir(parents=True)
        path.write_text(SECRET)
        return task

    async def snapshot(self) -> list[str]:
        """任务和事件的全部内容，用来证明"什么都没变"。"""
        rows = await self.db.scalars(
            text("SELECT t::text FROM tasks t UNION ALL SELECT e::text FROM task_events e "
                 "UNION ALL SELECT r::text FROM task_turns r ORDER BY 1")
        )
        result = list(rows)
        await self.db.commit()
        return result


@pytest.fixture
async def world(db_session, tmp_path, monkeypatch) -> World:
    monkeypatch.setattr(settings, "workspace_root", tmp_path)
    alice, bob = User(username="alice"), User(username="bob")
    db_session.add_all([alice, bob])
    await db_session.commit()
    return World(alice, bob, db_session)


def url(path: str, task_id) -> str:
    return path.replace("{task_id}", str(task_id)).replace("{name}", "patch")


# 要请求体的接口给一个合法的：不带 body 会在归属检查之前就被校验成 422，测不到归属
BODIES = {
    ("PATCH", "/tasks/{task_id}"): {"title": "新标题"},
    ("POST", "/tasks/{task_id}/turns"): {"prompt": "接着做"},
}


async def send(c: AsyncClient, method: str, path: str, task_id, headers: dict | None = None):
    # 归属检查失效时，外人打开 running 任务的事件流会一直推下去：用超时让测试失败，而不是卡死
    async with asyncio.timeout(5):
        return await c.request(method, url(path, task_id), headers=headers, json=BODIES.get((method, path)))


def test_matrix_covers_known_routes():
    """防止矩阵自己变空：OpenAPI 的路径写法变了的话，上面的列表会悄悄少掉接口。"""
    assert len(TASK_ROUTES) >= 4


@pytest.mark.parametrize("status, cancel_requested", STATES)
@pytest.mark.parametrize("method, path", TASK_ROUTES)
async def test_stranger_gets_same_404_as_nonexistent(
    anon_client: AsyncClient, world: World, method, path, status, cancel_requested
):
    task = await world.task(status, cancel_requested)
    before = await world.snapshot()

    stranger = await send(anon_client, method, path, task.id, auth(world.bob))
    missing = await send(anon_client, method, path, uuid.uuid4(), auth(world.bob))

    assert stranger.status_code == 404
    assert (stranger.status_code, stranger.text) == (missing.status_code, missing.text)
    assert SECRET not in stranger.text
    # 状态码对还不够：可能回了 404，数据却已经改了
    assert await world.snapshot() == before


@pytest.mark.parametrize("method, path", TASK_ROUTES)
async def test_anonymous_gets_401(anon_client: AsyncClient, world: World, method, path):
    task = await world.task(TaskStatus.PENDING)
    before = await world.snapshot()
    assert (await send(anon_client, method, path, task.id)).status_code == 401
    assert await world.snapshot() == before


# 主人在每个接口上都要能用。没有这一组，把接口全改成"永远 404"也能通过上面的测试
# 键是 (方法, 路径)
OWNER_EXPECTED = {
    ("GET", "/tasks/{task_id}"): (TaskStatus.SUCCEEDED, 200),
    ("PATCH", "/tasks/{task_id}"): (TaskStatus.SUCCEEDED, 200),
    ("DELETE", "/tasks/{task_id}"): (TaskStatus.SUCCEEDED, 204),
    ("GET", "/tasks/{task_id}/turns"): (TaskStatus.SUCCEEDED, 200),
    ("POST", "/tasks/{task_id}/turns"): (TaskStatus.SUCCEEDED, 201),
    ("POST", "/tasks/{task_id}/archive"): (TaskStatus.SUCCEEDED, 200),
    ("POST", "/tasks/{task_id}/unarchive"): (TaskStatus.SUCCEEDED, 200),
    ("GET", "/tasks/{task_id}/usage"): (TaskStatus.SUCCEEDED, 200),
    ("POST", "/tasks/{task_id}/cancel"): (TaskStatus.RUNNING, 202),
    ("GET", "/tasks/{task_id}/events"): (TaskStatus.SUCCEEDED, 200),
    ("GET", "/tasks/{task_id}/artifacts/{name}"): (TaskStatus.SUCCEEDED, 200),
}


@pytest.mark.parametrize("method, path", TASK_ROUTES)
async def test_owner_is_allowed(anon_client: AsyncClient, world: World, method, path):
    assert (method, path) in OWNER_EXPECTED, "新接口：在 OWNER_EXPECTED 里补上主人应得的结果"
    status, expected = OWNER_EXPECTED[(method, path)]
    task = await world.task(status)
    r = await send(anon_client, method, path, task.id, auth(world.alice))
    assert r.status_code == expected
    if expected != 204:  # 204 没有响应体
        assert SECRET in r.text


async def test_lists_only_show_own_tasks(anon_client: AsyncClient, world: World):
    await world.task(TaskStatus.PENDING)
    for path, empty in (("/tasks", {"items": [], "next_cursor": None}), ("/repos", [])):
        assert (await anon_client.get(path, headers=auth(world.bob))).json() == empty
        assert (await anon_client.get(path, headers=auth(world.alice))).json() != empty
