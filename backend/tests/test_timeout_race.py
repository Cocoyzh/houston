"""S3-D3 竞态回归：比赛结束后的收尾期间，外面又来一次取消（worker 关停，或者任何包在外层的 asyncio.timeout）。

S3-D2 版的 main.py 里，这段收尾（249-251 行）不在 try/except CancelledError 的保护范围里：
外层的取消一到，_stop 里"等执行器停完"的 await 被打断，执行器被丢在后台继续清理，
异常却先传了出去。外层如果在这时写终态，容器还没停。现在收尾在 race.run_until_stopped 的 finally 里，
由 race.cancel_and_wait 等到底。

期望（D2 的规则）：异常传到 execute_task 外面时，执行器的 finally（停沙箱）已经跑完，没有子任务残留。
"""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.user import User
from app.worker.executors.base import ExecutionContext, ExecutionResult, Executor
from app.worker.task import EXECUTORS, execute_task
from tests.worker_patch import patch_worker


@pytest.fixture(autouse=True)
def worker_db(engine, monkeypatch):
    patch_worker(monkeypatch, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(settings, "cancel_poll_interval", 0.05)


class SlowCleanupExecutor(Executor):
    """一直跑；被取消后在 finally 里花 cleanup 秒"停沙箱"。只记标记，不碰数据库。"""

    name = "slow_cleanup"

    def __init__(self, cleanup: float) -> None:
        self.cleanup = cleanup
        self.started = asyncio.Event()
        self.cleanup_started = asyncio.Event()
        self.cleanup_done = False

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        self.started.set()
        try:
            await asyncio.sleep(30)
            return ExecutionResult(success=True, message="不该走到这里")
        finally:
            self.cleanup_started.set()
            await asyncio.sleep(self.cleanup)  # 模拟 docker stop + rm
            self.cleanup_done = True


def _children() -> list[asyncio.Task]:
    return [
        t for t in asyncio.all_tasks()
        if t.get_name().startswith(("run-", "watch-", "lease-", "heartbeat-")) and not t.done()
    ]  # fmt: skip


async def test_outer_cancel_during_post_race_cleanup(engine, db_session: AsyncSession, monkeypatch):
    ex = SlowCleanupExecutor(cleanup=0.5)
    monkeypatch.setitem(EXECUTORS, ex.name, ex)

    db_session.add(User(id=settings.dev_user_id, username="dev"))
    await db_session.flush()
    task = Task(title="t", prompt="p", user_id=settings.dev_user_id,
                status=TaskStatus.RUNNING, attempt=1, executor_type=ex.name)  # fmt: skip
    db_session.add(task)
    await db_session.commit()

    runner = asyncio.create_task(execute_task(task, "w1"))
    await asyncio.wait_for(ex.started.wait(), 5)

    # ① 让看门狗赢：执行收到 cancel，开始 0.5 秒的清理。此时它停在比赛结束后的收尾里，等执行器停完
    async with async_sessionmaker(engine)() as s:
        await s.execute(Task.__table__.update().where(Task.id == task.id).values(cancel_requested=True))
        await s.commit()
    await asyncio.wait_for(ex.cleanup_started.wait(), 5)

    # ② 清理进行到一半，外面再来一次取消（= 超时的闹钟响了）
    await asyncio.sleep(0.1)
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner

    # ③ 异常已经传到 execute_task 外面。就在这一刻：清理做完了吗？子任务还在吗？
    cleaned_when_returned = ex.cleanup_done
    left = [t.get_name() for t in _children()]

    # 收拾残留，免得失败时后台任务在 engine 关闭后还在跑
    await asyncio.gather(*_children(), return_exceptions=True)

    assert cleaned_when_returned, (
        "execute_task 已经把取消抛出去了，执行器的 finally 还没跑完：外层此时写终态，容器还没停"
    )
    assert left == [], f"子任务残留：{left}"
