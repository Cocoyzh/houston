"""项目列表（S3-D4，前端左侧栏用）。

后端还没有"项目"实体（S5 多租户时再建 projects 表），这里把 repo_url 当作项目：
同一个仓库的任务算一个项目，没关联仓库的任务（mock）单独一组，repo_url 为 null。
"""

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser
from app.db.session import get_session
from app.models.task import Task
from app.schemas.task import RepoSummary

router = APIRouter(prefix="/repos", tags=["repos"])


@router.get("", response_model=list[RepoSummary])
async def list_repos(user: CurrentUser, session: AsyncSession = Depends(get_session)):
    """按仓库聚合当前用户的任务：每个仓库的任务数和最近一次提交时间，最近活跃的排前面。

    必须带 user_id 过滤：聚合结果本身就会泄露信息（别人有哪些仓库、提交了多少任务）。
    GROUP BY 把 NULL 归成一组，所以"未关联仓库"自然是其中一行。
    """
    last_task_at = func.max(Task.created_at).label("last_task_at")
    totals = (
        select(Task.repo_url, func.count().label("task_count"), last_task_at)
        .where(Task.user_id == user.id)
        .group_by(Task.repo_url)
        .subquery()
    )
    # 每个仓库最近的一个任务（P0.5）：DISTINCT ON 按 repo_url 分组，每组取 ORDER BY 排在第一的那一行。
    # 和上面的聚合分开写：聚合里没法直接拿"最大 created_at 那一行的其他列"
    latest = (
        select(Task.repo_url, Task.ref, Task.test_command)
        .where(Task.user_id == user.id)
        .distinct(Task.repo_url)
        .order_by(Task.repo_url, Task.created_at.desc(), Task.id.desc())
        .subquery()
    )
    stmt = (
        select(totals, latest.c.ref, latest.c.test_command)
        # IS NOT DISTINCT FROM：repo_url 为 NULL 的那一组也要连上，用 = 的话 NULL = NULL 不成立
        .join(latest, totals.c.repo_url.is_not_distinct_from(latest.c.repo_url))
        .order_by(totals.c.last_task_at.desc())
    )
    rows = (await session.execute(stmt)).all()
    return [
        RepoSummary(repo_url=r.repo_url, task_count=r.task_count, last_task_at=r.last_task_at,
                    last_ref=r.ref, last_test_command=r.test_command)
        for r in rows
    ]
