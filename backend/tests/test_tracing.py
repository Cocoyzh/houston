"""S5-D4 追踪：每个任务一条 trace，API 的 POST span 是根，worker 的 span 都挂在它下面。

  POST /tasks（API，自动埋点）
    └─ task.execute（worker，父亲来自 tasks.trace_context；每个 attempt 一个）
         ├─ claim
         └─ sandbox.run
              └─ tool.<name>（由 Rove 的 tool_call / tool_result 配对生成）

span 来自 conftest 装的 InMemory 导出器（Simple：结束即可见）。
"""

import sys
import time
import uuid
from pathlib import Path

import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.tracing import current_trace_context, tracer
from app.models.task import Task, TaskStatus
from app.models.user import User
from app.services import claiming
from app.worker.executors.base import ExecutionContext, ExecutionResult, Executor
from app.worker.executors.rove import RoveExecutor
from app.worker.task import EXECUTORS, execute_task
from tests.worker_patch import patch_worker

FAKE_ROVE = Path(__file__).parent / "executors" / "fake_rove.py"


@pytest.fixture
def worker_db(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    patch_worker(monkeypatch, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))


def use_fake_rove(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *argv: str) -> None:
    ex = RoveExecutor(command=[sys.executable, str(FAKE_ROVE), *argv], workspace_root=tmp_path)
    monkeypatch.setitem(EXECUTORS, "rove", ex)


def by_name(spans, name: str) -> list[ReadableSpan]:
    return [s for s in spans.get_finished_spans() if s.name == name]


def one(spans, name: str) -> ReadableSpan:
    found = by_name(spans, name)
    assert len(found) == 1, f"{name}: {len(found)} 个，全部 span：{[s.name for s in spans.get_finished_spans()]}"
    return found[0]


def is_child(child: ReadableSpan, parent: ReadableSpan) -> bool:
    return (
        child.parent is not None
        and child.parent.span_id == parent.context.span_id
        and child.context.trace_id == parent.context.trace_id
    )


async def submit_and_claim(client, engine: AsyncEngine, executor_type: str = "rove") -> Task:
    """走真实的 POST /tasks 建任务，再用真实的认领 SQL 把它领出来（和 worker 主循环拿到的是同一种对象）。"""
    r = await client.post("/tasks", json={"title": "t", "prompt": "p", "executor_type": executor_type})
    assert r.status_code == 201, r.text
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        task = await claiming.claim(s, "worker-test", strategy="skip_locked")
    assert task is not None and str(task.id) == r.json()["id"]
    return task


# ---------- 核心：API → PG → worker 是同一条 trace ----------


async def test_one_trace_from_post_to_tools(client, engine, worker_db, monkeypatch, tmp_path, spans):
    use_fake_rove(monkeypatch, tmp_path, "tool_error")  # bash 失败、read_file 成功，任务本身成功
    task = await submit_and_claim(client, engine)

    # 任务行里存的是 POST span 的 traceparent：00-<trace_id>-<span_id>-<flags>
    traceparent = task.trace_context["traceparent"]
    assert traceparent.startswith("00-")

    t0 = time.time_ns()
    await execute_task(task, "worker-test", claimed_ns=(t0, t0 + 1_000_000))

    post = one(spans, "POST /tasks")
    assert post.kind == SpanKind.SERVER
    assert post.attributes["task.id"] == str(task.id)
    _, trace_hex, span_hex, _ = traceparent.split("-")
    assert (f"{post.context.trace_id:032x}", f"{post.context.span_id:016x}") == (trace_hex, span_hex)

    execute = one(spans, "task.execute")
    assert is_child(execute, post), "worker 的 task.execute 必须挂在 API 的 POST span 下面"
    assert execute.attributes["task.id"] == str(task.id)
    assert execute.attributes["task.outcome"] == "succeeded"
    assert execute.status.status_code == StatusCode.UNSET

    claim = one(spans, "claim")
    assert is_child(claim, execute)
    assert (claim.start_time, claim.end_time) == (t0, t0 + 1_000_000)
    assert execute.start_time == t0, "task.execute 从认领开始算，claim 才落在它的时间范围里"

    run = one(spans, "sandbox.run")
    assert is_child(run, execute)
    bash, read_file = one(spans, "tool.bash"), one(spans, "tool.read_file")
    assert is_child(bash, run) and is_child(read_file, run)
    assert bash.status.status_code == StatusCode.ERROR  # 工具失败
    assert read_file.status.status_code == StatusCode.UNSET
    assert run.start_time <= bash.start_time <= bash.end_time <= read_file.start_time <= run.end_time


async def test_failed_task_marks_execute_error(client, engine, worker_db, monkeypatch, tmp_path, spans):
    use_fake_rove(monkeypatch, tmp_path, "exit", "max_steps", "5")
    task = await submit_and_claim(client, engine)
    await execute_task(task, "worker-test")

    execute = one(spans, "task.execute")
    assert execute.attributes["task.outcome"] == "failed"
    assert execute.status.status_code == StatusCode.ERROR
    run = one(spans, "sandbox.run")
    assert run.attributes["process.exit_code"] == 5
    assert run.status.status_code == StatusCode.ERROR


async def test_dangling_tool_call_is_ended_as_error(client, engine, worker_db, monkeypatch, tmp_path, spans):
    """Rove 死在工具调用中途：tool_call 等不到 tool_result。不强制结束的话这个 span 永远不会被导出。"""
    use_fake_rove(monkeypatch, tmp_path, "tool_then_sigkill")
    task = await submit_and_claim(client, engine)
    await execute_task(task, "worker-test")

    bash = one(spans, "tool.bash")
    assert is_child(bash, one(spans, "sandbox.run"))
    assert bash.status.status_code == StatusCode.ERROR
    assert "no tool_result" in bash.status.description


# ---------- 重派：每个 attempt 读同一个 trace_context ----------


class StubExecutor(Executor):
    name = "stub"

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        return ExecutionResult(success=True, message="ok")


async def seed_running(db_session: AsyncSession, trace_context, attempt: int = 1) -> Task:
    db_session.add(User(id=settings.dev_user_id, username="dev"))
    await db_session.flush()
    task = Task(title="t", prompt="p", user_id=settings.dev_user_id, status=TaskStatus.RUNNING,
                attempt=attempt, executor_type="stub", trace_context=trace_context)  # fmt: skip
    db_session.add(task)
    await db_session.commit()
    return task


async def test_redispatched_attempts_share_one_trace(db_session, worker_db, monkeypatch, spans):
    monkeypatch.setitem(EXECUTORS, "stub", StubExecutor())
    with tracer.start_as_current_span("POST /tasks") as post:
        trace_context = current_trace_context()
    task = await seed_running(db_session, trace_context, attempt=1)

    await execute_task(task, "worker-a")
    # 模拟回收器重派后被另一个 worker 认领：attempt + 1，trace_context 不变
    await db_session.execute(
        update(Task).where(Task.id == task.id).values(status=TaskStatus.RUNNING, attempt=2)
    )
    await db_session.commit()
    task2 = (await db_session.execute(select(Task).where(Task.id == task.id))).scalar_one()
    await db_session.refresh(task2)
    await execute_task(task2, "worker-b")

    executes = by_name(spans, "task.execute")
    assert sorted(s.attributes["task.attempt"] for s in executes) == [1, 2]
    for s in executes:
        assert s.parent is not None and s.parent.span_id == post.get_span_context().span_id
        assert s.context.trace_id == post.get_span_context().trace_id


# ---------- 追踪坏了，任务照跑 ----------


@pytest.mark.parametrize(
    "trace_context",
    [None, {}, {"traceparent": "garbage"}, {"traceparent": 123}, ["not", "a", "dict"]],
    ids=["null", "empty", "garbage", "non-str", "non-dict"],
)
async def test_missing_or_bad_trace_context_starts_new_root(db_session, worker_db, monkeypatch, spans, trace_context):
    monkeypatch.setitem(EXECUTORS, "stub", StubExecutor())
    task = await seed_running(db_session, trace_context)
    await execute_task(task, "worker-test")

    execute = one(spans, "task.execute")
    assert execute.parent is None, "没有可用的父亲：task.execute 自己当根"
    assert execute.attributes["task.outcome"] == "succeeded"
    async with async_sessionmaker(db_session.bind)() as s:
        assert (await s.scalar(select(Task.status).where(Task.id == task.id))) == TaskStatus.SUCCEEDED


def test_no_current_span_means_null_trace_context():
    """不在任何 span 里（或者 API 没启用追踪）时 inject 什么都写不出来：存 NULL，而不是 {}。"""
    assert current_trace_context() is None


async def test_trace_context_not_exposed_in_api(client, spans):
    r = await client.post("/tasks", json={"title": "t", "prompt": "p"})
    assert r.status_code == 201
    assert "trace_context" not in r.json()
    assert uuid.UUID(r.json()["id"])


def test_trace_url_only_accepts_a_well_formed_trace_id(monkeypatch):
    """traceparent 可能来自客户端：坏的内容不能进链接。没配 trace_ui_url 就没有链接。"""
    from app.core.tracing import trace_url

    good = {"traceparent": f"00-{'a' * 32}-{'b' * 16}-01"}
    monkeypatch.setattr(settings, "trace_ui_url", None)
    assert trace_url(good) is None
    monkeypatch.setattr(settings, "trace_ui_url", "http://jaeger/")
    assert trace_url(good) == f"http://jaeger/trace/{'a' * 32}"
    for bad in (None, "x", {}, {"traceparent": "javascript:alert(1)"}, {"traceparent": f"00-{'a' * 31}/-{'b' * 16}-01"}):
        assert trace_url(bad) is None
