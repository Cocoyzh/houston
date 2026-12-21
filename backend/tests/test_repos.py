"""S3-D4 项目栏：GET /repos 聚合 + GET /tasks?repo_url= / ?no_repo= 筛选。

直接往库里插任务，不走 POST /tasks：带 repo_url 的提交会调 ls-remote 访问网络。
"""

import uuid
from datetime import datetime, timedelta, timezone

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.task import Task
from app.models.user import User

REPO_A = "https://github.com/acme/a"
REPO_B = "https://github.com/acme/b"
T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
SHA = "0" * 40  # CHECK 约束要求 repo_url 和 commit_sha 成对出现


async def _seed(db_session: AsyncSession) -> None:
    """A 仓库 3 个、B 仓库 1 个（最新）、无仓库 2 个；另一个用户在 A 有 5 个。"""
    other = uuid.uuid4()
    db_session.add_all([User(id=settings.dev_user_id, username="dev"), User(id=other, username="other")])
    await db_session.flush()
    rows = [
        (REPO_A, 0), (REPO_A, 1), (REPO_A, 2),
        (None, 3), (None, 4),
        (REPO_B, 5),
    ]
    for repo, minutes in rows:
        db_session.add(Task(title=f"t{minutes}", prompt="p", user_id=settings.dev_user_id,
                            repo_url=repo, commit_sha=SHA if repo else None, created_at=T0 + timedelta(minutes=minutes)))
    for i in range(5):
        db_session.add(Task(title=f"other{i}", prompt="p", user_id=other, repo_url=REPO_A, commit_sha=SHA,
                            created_at=T0 + timedelta(minutes=10 + i)))
    await db_session.commit()


async def test_repos_groups_by_repo_and_orders_by_latest(client: AsyncClient, db_session: AsyncSession) -> None:
    await _seed(db_session)
    r = await client.get("/repos")
    assert r.status_code == 200
    got = [(x["repo_url"], x["task_count"]) for x in r.json()]
    # 最近活跃的在前；NULL 自成一组；别的用户的 5 个任务不计入 A
    assert got == [(REPO_B, 1), (None, 2), (REPO_A, 3)]


async def test_repos_remember_last_ref_and_test_command(client: AsyncClient, db_session: AsyncSession) -> None:
    """P0.5：每个仓库带上最近一个任务的分支和测试命令，新建任务时默认填上。
    最近 = 这个用户的；别的用户在同一个仓库更晚提交的任务不算（它的分支和命令不能泄露过来）。"""
    other = uuid.uuid4()
    db_session.add_all([User(id=settings.dev_user_id, username="dev"), User(id=other, username="other")])
    await db_session.flush()
    for minutes, ref, cmd, repo, owner in [
        (0, "main", "pytest", REPO_A, settings.dev_user_id),
        (2, "dev", "pytest -q", REPO_A, settings.dev_user_id),     # A 的最新一个
        (1, "old", "make test", REPO_A, settings.dev_user_id),
        (9, "secret", "leak", REPO_A, other),                      # 别人的，更晚
        (3, None, None, None, settings.dev_user_id),
        (4, None, "true", None, settings.dev_user_id),             # 无仓库组的最新一个
    ]:
        db_session.add(Task(title="t", prompt="p", user_id=owner, repo_url=repo, commit_sha=SHA if repo else None,
                            ref=ref, test_command=cmd, created_at=T0 + timedelta(minutes=minutes)))
    await db_session.commit()
    got = {x["repo_url"]: (x["task_count"], x["last_ref"], x["last_test_command"])
           for x in (await client.get("/repos")).json()}
    assert got == {REPO_A: (3, "dev", "pytest -q"), None: (2, None, "true")}


async def test_list_tasks_filters_by_repo_url(client: AsyncClient, db_session: AsyncSession) -> None:
    await _seed(db_session)
    r = await client.get("/tasks", params={"repo_url": REPO_A})
    assert r.status_code == 200
    items = r.json()["items"]
    assert [t["title"] for t in items] == ["t2", "t1", "t0"]  # 只有自己的，按时间倒序


async def test_list_tasks_no_repo_uses_is_null(client: AsyncClient, db_session: AsyncSession) -> None:
    await _seed(db_session)
    r = await client.get("/tasks", params={"no_repo": "true"})
    assert [t["title"] for t in r.json()["items"]] == ["t4", "t3"]


async def test_repo_filter_pagination_stays_in_filtered_set(client: AsyncClient, db_session: AsyncSession) -> None:
    """翻页带着同样的筛选参数，游标在筛选后的结果集里定位，不会混进别的仓库。"""
    await _seed(db_session)
    p1 = (await client.get("/tasks", params={"repo_url": REPO_A, "limit": 2})).json()
    assert [t["title"] for t in p1["items"]] == ["t2", "t1"]
    p2 = (await client.get("/tasks", params={"repo_url": REPO_A, "limit": 2, "before": p1["next_cursor"]})).json()
    assert [t["title"] for t in p2["items"]] == ["t0"]
    assert p2["next_cursor"] is None


async def test_repo_url_and_no_repo_are_mutually_exclusive(client: AsyncClient) -> None:
    r = await client.get("/tasks", params={"repo_url": REPO_A, "no_repo": "true"})
    assert r.status_code == 400
