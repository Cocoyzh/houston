"""S2-D6 失败分类落库：终态 error 事件的 payload 里有 failure_kind / retryable / reason / facts。

覆盖 task.finish 的三个入口：
  ① 执行器未注册 → config
  ② executor.run() 抛异常 → classify_exception（仓库检出失败、我们自己的 bug）
  ③ 正常返回 → 执行器给的 failure；执行器没给 → unknown（fail closed）
"""

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.models.user import User
from app.worker.executors.base import ExecutionContext, ExecutionResult, Executor
from app.worker.failures import Failure, FailureKind
from app.worker.repo import CheckoutRejected, CheckoutUnavailable
from app.worker.task import EXECUTORS, execute_task
from app.worker.terminal import write_result
from tests.worker_patch import patch_worker


async def _seed_running(db_session: AsyncSession, executor_type: str = "stub") -> Task:
    db_session.add(User(id=settings.dev_user_id, username="dev"))
    await db_session.flush()
    task = Task(title="t", prompt="p", user_id=settings.dev_user_id,
                status=TaskStatus.RUNNING, attempt=1, executor_type=executor_type)  # fmt: skip
    db_session.add(task)
    await db_session.commit()
    return task


async def _terminal_event(engine: AsyncEngine, task_id: uuid.UUID) -> tuple[TaskStatus, TaskEvent]:
    async with async_sessionmaker(engine)() as s:
        status = (await s.execute(select(Task.status).where(Task.id == task_id))).scalar_one()
        event = (
            await s.execute(
                select(TaskEvent).where(
                    TaskEvent.task_id == task_id, TaskEvent.type.in_(("done", "error"))
                )
            )
        ).scalar_one()
    return status, event


class StubExecutor(Executor):
    name = "stub"

    def __init__(self, outcome: ExecutionResult | BaseException) -> None:
        self.outcome = outcome

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


@pytest.fixture
def worker_db(engine, monkeypatch):
    """execute_task 内部用 SessionLocal（开发库），换成测试库。"""
    patch_worker(monkeypatch, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))


async def run_with(monkeypatch, task: Task, outcome) -> None:
    monkeypatch.setitem(EXECUTORS, "stub", StubExecutor(outcome))
    await execute_task(task, "worker-test")


# ---------- terminal.write_result 本身 ----------

async def test_failure_payload_written_with_status(engine, db_session):
    task = await _seed_running(db_session)
    failure = Failure(FailureKind.UPSTREAM_TRANSIENT, "rate_limited", {"exit_code": 3})
    async with async_sessionmaker(engine)() as s:
        assert await write_result(s, task.id, 1, success=False, message="429", failure=failure)

    status, event = await _terminal_event(engine, task.id)
    assert status == TaskStatus.FAILED
    assert event.type == "error"
    assert event.payload == {
        "failure_kind": "upstream_transient",
        "retryable": True,
        "reason": "rate_limited",
        "facts": {"exit_code": 3},
    }


async def test_success_has_no_failure_payload(engine, db_session):
    task = await _seed_running(db_session)
    async with async_sessionmaker(engine)() as s:
        assert await write_result(s, task.id, 1, success=True, message="ok")
    status, event = await _terminal_event(engine, task.id)
    assert status == TaskStatus.SUCCEEDED and event.type == "done" and event.payload is None


async def test_stale_write_does_not_write_failure(engine, db_session):
    """fencing 被拒时不写 error 事件，自然也不会留下一条孤零零的分类。"""
    task = await _seed_running(db_session)
    async with async_sessionmaker(engine)() as s:
        ok = await write_result(s, task.id, 0, success=False, message="late",
                                      failure=Failure(FailureKind.OOM, "oom_killed"))  # fmt: skip
    assert ok is False
    async with async_sessionmaker(engine)() as s:
        types = (await s.execute(select(TaskEvent.type).where(TaskEvent.task_id == task.id))).scalars().all()
    assert types == ["stale_write_rejected"]


# ---------- 三个入口 ----------

async def test_entry1_unknown_executor_is_config(engine, db_session, worker_db):
    task = await _seed_running(db_session, executor_type="no-such-executor")
    await execute_task(task, "worker-test")
    _, event = await _terminal_event(engine, task.id)
    assert event.payload["failure_kind"] == "config"
    assert event.payload["reason"] == "unknown_executor"
    assert event.payload["facts"] == {"executor_type": "no-such-executor"}


@pytest.mark.parametrize(
    ("exc", "kind", "retryable"),
    [
        (CheckoutRejected("deadbeef is a tree, not a commit"), "repo_rejected", False),
        (CheckoutUnavailable("git fetch timed out after 60s"), "upstream_transient", True),
        (KeyError("bug"), "unknown", False),
    ],
)
async def test_entry2_exception_is_classified(engine, db_session, worker_db, monkeypatch, exc, kind, retryable):
    task = await _seed_running(db_session)
    await run_with(monkeypatch, task, exc)
    status, event = await _terminal_event(engine, task.id)
    assert status == TaskStatus.FAILED
    assert event.payload["failure_kind"] == kind
    assert event.payload["retryable"] is retryable
    assert event.payload["reason"] == type(exc).__name__


async def test_entry3_executor_failure_passed_through(engine, db_session, worker_db, monkeypatch):
    task = await _seed_running(db_session)
    failure = Failure(FailureKind.AGENT_INCOMPLETE, "max_steps", {"exit_code": 5, "oom_killed": True})
    await run_with(monkeypatch, task, ExecutionResult(success=False, message="[rove] max_steps", failure=failure))
    _, event = await _terminal_event(engine, task.id)
    assert event.payload == failure.to_payload()


async def test_entry3_failure_without_classification_fails_closed(engine, db_session, worker_db, monkeypatch):
    task = await _seed_running(db_session)
    await run_with(monkeypatch, task, ExecutionResult(success=False, message="something broke"))
    _, event = await _terminal_event(engine, task.id)
    assert event.payload["failure_kind"] == "unknown"
    assert event.payload["retryable"] is False
