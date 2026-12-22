"""P0 第 2 步：任务记下用哪把 key 和模型；worker 给每个 attempt 发临时凭证；真 key 不进沙箱。"""

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.services.events import FencedOut
from app.services.llm_access import LlmAccess, find_grant
from app.worker import context, task as worker_task
from app.worker.executors.base import ExecutionResult, Executor
from app.worker.executors.rove import RoveExecutor
from tests.test_auth import fast_bcrypt, jwt_headers  # noqa: F401 fast_bcrypt 是 autouse fixture
from tests.test_llm_keys import add
from tests.worker_patch import patch_worker

TASK = {"title": "t", "prompt": "p", "executor_type": "rove"}


async def test_task_remembers_key_and_model(anon_client, db_session):
    h = await jwt_headers(anon_client)
    key = await add(anon_client, h, fast_model="deepseek-flash", model="deepseek-v4-pro")
    r = await anon_client.post("/tasks", headers=h, json=TASK | {"llm_key_id": key["id"]})
    assert r.status_code == 201 and (r.json()["llm_key_id"], r.json()["llm_model"]) == (key["id"], "deepseek-v4-pro")
    r2 = await anon_client.post("/tasks", headers=h, json=TASK | {"llm_key_id": key["id"], "llm_model": "other"})
    assert r2.json()["llm_model"] == "other"
    # 之后改 key 的默认模型，已提交的任务不变
    edit = {"name": "个人", "model": "new", "max_tokens_per_task": None}
    assert (await anon_client.put(f"/llm/keys/{key['id']}", headers=h, json=edit)).json()["max_tokens_per_task"] is None
    task = await db_session.get(Task, uuid.UUID(r.json()["id"]))
    assert (task.llm_model, task.llm_fast_model) == ("deepseek-v4-pro", "deepseek-flash")
    # 删 key 不删任务
    assert (await anon_client.delete(f"/llm/keys/{key['id']}", headers=h)).status_code == 204
    got = (await anon_client.get(f"/tasks/{r.json()['id']}", headers=h)).json()
    assert (got["llm_key_id"], got["llm_model"]) == (None, "deepseek-v4-pro")


async def test_cannot_use_someone_elses_key(anon_client, db_session):
    a, b = await jwt_headers(anon_client, "alice"), await jwt_headers(anon_client, "bob")
    key = await add(anon_client, a)
    stolen, missing = [
        await anon_client.post("/tasks", headers=b, json=TASK | {"llm_key_id": i}) for i in (key["id"], str(uuid.uuid4()))
    ]
    assert stolen.status_code == 422 and stolen.json() == missing.json()
    assert (await anon_client.post("/tasks", headers=a, json=TASK | {"llm_model": "m"})).status_code == 422
    assert await db_session.scalar(select(Task.id)) is None


async def test_default_limit(anon_client):
    assert (await add(anon_client, await jwt_headers(anon_client)))["max_tokens_per_task"] == 5_000_000


async def _running_task(anon_client, db_session) -> Task:
    h = await jwt_headers(anon_client)
    key = await add(anon_client, h)
    r = await anon_client.post("/tasks", headers=h, json=TASK | {"llm_key_id": key["id"]})
    task = await db_session.get(Task, uuid.UUID(r.json()["id"]))
    task.status, task.attempt = TaskStatus.RUNNING, 1
    await db_session.commit()
    return task


async def test_worker_issues_credential_to_executor_and_does_not_meter(anon_client, engine, db_session, monkeypatch):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    patch_worker(monkeypatch, "SessionLocal", sessions)
    task = await _running_task(anon_client, db_session)
    seen = {}

    class Probe(Executor):
        name = "probe"

        async def run(self, ctx):
            async with sessions() as s:
                seen.update(ctx=ctx, grant=await find_grant(s, ctx.llm.token))
            return ExecutionResult(True, "ok")

    monkeypatch.setitem(worker_task.EXECUTORS, "rove", Probe())
    await worker_task.execute_task(task, "w1")
    ctx, grant = seen["ctx"], seen["grant"]
    assert grant.task_id == task.id and grant.models == {"deepseek-flash"} and ctx.record_usage is None
    assert ctx.llm.token not in repr(ctx)
    async with sessions() as s:
        assert (await s.get(Task, task.id)).status is TaskStatus.SUCCEEDED
        assert await find_grant(s, ctx.llm.token) is None  # 任务一结束就失效


async def test_issue_is_fenced(anon_client, engine, db_session, monkeypatch):
    patch_worker(monkeypatch, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    task = await _running_task(anon_client, db_session)
    task.attempt = 2
    await db_session.commit()
    db_session.expunge(task)
    task.attempt = 1  # 手里还是旧 attempt 的 worker
    with pytest.raises(FencedOut):
        await context.issue_llm_access(task)


def test_worker_llm_settings_never_reach_proxied_sandbox(monkeypatch):
    for k in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL_ID", "LLM_FAST_MODEL_ID", "LLM_CONTEXT_WINDOW"):
        monkeypatch.setenv(k, f"worker-{k}")
    env = RoveExecutor._build_env(LlmAccess("tok", "big", None))
    assert {k: v for k, v in env.items() if k.startswith("LLM_")} == {
        "LLM_API_KEY": "tok", "LLM_BASE_URL": "http://proxy:8000", "LLM_MODEL_ID": "big"}  # fmt: skip
    assert RoveExecutor._build_env(LlmAccess("tok", "big", "small"))["LLM_FAST_MODEL_ID"] == "small"


async def test_key_required_only_for_rove_when_configured(anon_client, monkeypatch):
    h = await jwt_headers(anon_client)
    assert (await anon_client.post("/tasks", headers=h, json=TASK)).status_code == 201
    monkeypatch.setattr(settings, "llm_key_required", True)
    r = await anon_client.post("/tasks", headers=h, json=TASK)
    assert (r.status_code, r.json()["detail"]) == (422, "LLM key required")
    r_pi = await anon_client.post("/tasks", headers=h, json=TASK | {"executor_type": "pi"})
    assert (r_pi.status_code, r_pi.json()["detail"]) == (422, "LLM key required")
    assert (await anon_client.post("/tasks", headers=h, json=TASK | {"executor_type": "mock"})).status_code == 201
