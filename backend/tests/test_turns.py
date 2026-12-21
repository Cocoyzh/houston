"""P0.5 多轮对话：任务即会话，追问在已结束的任务上开始新的一轮。

接口：
  ① 建任务时同一个事务里建第 1 轮
  ② 追问：任务回到 PENDING、轮次 + 1、turn_start_attempt = 当时的 attempt；上一轮的结局抄进它那一行；记 turn_started 事件
  ③ 没结束（pending / running）的任务追问 → 409，什么都不改
  ④ 幂等：同一个 key 重试 → 200，只多一轮
  ⑤ 并发：两个不带 key 的追问同时到 → 恰好一个 201、一个 409（行锁 + 状态检查）
  ⑥ 并发：两个带同一个 key 的追问 → 一个 201、一个 200，只多一轮（key 在拿到锁之后查）
  ⑦ 模型和测试命令：不传沿用；只传模型要有 key；别人的 key 当不存在；test_command 传 null 是清掉
回收器和 fencing：
  ⑧ attempt 跨轮累计，熔断按"这一轮执行了几次"算：第 3 轮的第 1 次失联放回队列，不进 DEAD
  ⑨ 上一轮的僵尸 worker 写不进新一轮：追问后（PENDING）和重新认领后（RUNNING，attempt 已 + 1）都被挡住
worker 端到端（假 Rove 的 turns 模式，照真 Rove 的 resume 契约走）：
  ⑩ 第 2 轮接在第 1 轮的检查点后面：历史里有两条用户消息，工作区里第 1 轮写的文件还在
  ⑪ 第 2 轮第一个 attempt 一份检查点都没写就挂了：重派后仍然带上这一轮的消息（否则用户这句话就丢了）
  ⑫ 第 2 轮写过检查点后挂了：重派按普通恢复处理，不再带 follow_up，这句话在历史里只出现一次
"""

import asyncio
import json
import sys
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.models.task_turn import TaskTurn
from app.services import claiming
from app.worker.executors.rove import RoveExecutor
from app.worker.task import EXECUTORS, execute_task
from app.worker.terminal import write_result
from tests.executors.test_rove_executor import FAKE_ROVE
from tests.test_auth import fast_bcrypt, jwt_headers  # noqa: F401 fast_bcrypt 是 autouse fixture
from tests.test_llm_keys import add
from tests.worker_patch import patch_worker

TASK = {"title": "slugify", "prompt": "写 slugify", "executor_type": "mock", "test_command": "pytest"}


async def _create(client, **change) -> dict:
    r = await client.post("/tasks", json=TASK | change)
    assert r.status_code == 201, r.text
    return r.json()


async def _set(db_session, task_id, **values) -> None:
    await db_session.execute(update(Task).where(Task.id == task_id).values(**values))
    await db_session.commit()


async def _turns(db_session, task_id) -> list[TaskTurn]:
    rows = (await db_session.scalars(
        select(TaskTurn).where(TaskTurn.task_id == task_id).order_by(TaskTurn.turn)
        .execution_options(populate_existing=True)
    )).all()
    await db_session.commit()
    return list(rows)


# ① ② ---------------------------------------------------------------------------------------------

async def test_create_task_creates_turn_one(client, db_session):
    task = await _create(client)
    assert task["turn"] == 1
    [t1] = await _turns(db_session, task["id"])
    assert (t1.turn, t1.prompt, t1.test_command, t1.first_attempt, t1.status) == (1, "写 slugify", "pytest", 1, None)
    r = await client.get(f"/tasks/{task['id']}/turns")
    assert [t["turn"] for t in r.json()] == [1]


async def test_follow_up_reopens_finished_task(client, db_session):
    task = await _create(client)
    await _set(db_session, task["id"], status=TaskStatus.SUCCEEDED, attempt=2, finished_at=func.now(),
               cancel_requested=True, worker_id="worker-a")

    r = await client.post(f"/tasks/{task['id']}/turns", json={"prompt": "下划线也转成短横线"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["status"], body["turn"], body["attempt"], body["finished_at"], body["cancel_requested"]) == \
        ("pending", 2, 2, None, False)

    row = await db_session.get(Task, task["id"], populate_existing=True)
    assert (row.turn_start_attempt, row.worker_id) == (2, None)
    t1, t2 = await _turns(db_session, task["id"])
    assert t1.status == TaskStatus.SUCCEEDED and t1.finished_at is not None   # 上一轮的结局抄过去了
    assert (t2.turn, t2.prompt, t2.first_attempt, t2.status, t2.test_command) == \
        (2, "下划线也转成短横线", 3, None, "pytest")
    ev = (await db_session.scalars(select(TaskEvent).where(TaskEvent.task_id == row.id))).all()
    assert [(e.type, e.attempt, e.payload) for e in ev] == [("turn_started", 2, {"turn": 2, "first_attempt": 3})]


# ③ ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("status", [TaskStatus.PENDING, TaskStatus.RUNNING])
async def test_follow_up_on_unfinished_task_is_409(client, db_session, status):
    task = await _create(client)
    await _set(db_session, task["id"], status=status)
    r = await client.post(f"/tasks/{task['id']}/turns", json={"prompt": "再改改"})
    assert r.status_code == 409
    assert len(await _turns(db_session, task["id"])) == 1
    assert (await db_session.get(Task, task["id"], populate_existing=True)).turn == 1


@pytest.mark.parametrize("status", [TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.DEAD])
async def test_follow_up_after_failure_is_allowed(client, db_session, status):
    task = await _create(client)
    await _set(db_session, task["id"], status=status)
    r = await client.post(f"/tasks/{task['id']}/turns", json={"prompt": "测试没过，看看日志"})
    assert r.status_code == 201
    t1, _ = await _turns(db_session, task["id"])
    assert t1.status == status


# ④ ⑤ ⑥ ------------------------------------------------------------------------------------------

async def test_same_key_retry_returns_200_and_one_turn(client, db_session):
    task = await _create(client)
    await _set(db_session, task["id"], status=TaskStatus.SUCCEEDED)
    h = {"Idempotency-Key": "k1"}
    first = await client.post(f"/tasks/{task['id']}/turns", json={"prompt": "a"}, headers=h)
    again = await client.post(f"/tasks/{task['id']}/turns", json={"prompt": "a"}, headers=h)
    assert (first.status_code, again.status_code) == (201, 200)
    assert len(await _turns(db_session, task["id"])) == 2


async def test_concurrent_follow_ups_only_one_wins(client, db_session):
    task = await _create(client)
    await _set(db_session, task["id"], status=TaskStatus.SUCCEEDED)
    rs = await asyncio.gather(*[client.post(f"/tasks/{task['id']}/turns", json={"prompt": f"m{i}"})
                                for i in range(5)])
    assert sorted(r.status_code for r in rs) == [201, 409, 409, 409, 409]
    assert len(await _turns(db_session, task["id"])) == 2


async def test_concurrent_same_key_creates_one_turn(client, db_session):
    task = await _create(client)
    await _set(db_session, task["id"], status=TaskStatus.SUCCEEDED)
    h = {"Idempotency-Key": "same"}
    rs = await asyncio.gather(*[client.post(f"/tasks/{task['id']}/turns", json={"prompt": "x"}, headers=h)
                                for _ in range(5)])
    assert sorted(r.status_code for r in rs) == [200, 200, 200, 200, 201]
    assert len(await _turns(db_session, task["id"])) == 2


# ⑦ ---------------------------------------------------------------------------------------------

async def test_model_and_test_command_carry_over_or_change(anon_client, db_session):
    h = await jwt_headers(anon_client)
    key = await add(anon_client, h, model="deepseek-flash")
    other = await add(anon_client, h, name="另一把", model="deepseek-v4-pro")
    r = await anon_client.post("/tasks", headers=h, json=TASK | {"llm_key_id": key["id"]})
    task_id = r.json()["id"]

    async def follow(**body):
        await _set(db_session, task_id, status=TaskStatus.SUCCEEDED)
        return await anon_client.post(f"/tasks/{task_id}/turns", headers=h, json={"prompt": "p"} | body)

    r = await follow()                                            # 什么都不传：沿用
    assert (r.json()["llm_key_id"], r.json()["llm_model"], r.json()["test_command"]) == \
        (key["id"], "deepseek-flash", "pytest")
    r = await follow(llm_model="deepseek-chat")                   # 同一把 key 换模型
    assert (r.json()["llm_key_id"], r.json()["llm_model"]) == (key["id"], "deepseek-chat")
    r = await follow(llm_key_id=other["id"])                      # 换 key，模型取那把 key 的默认值
    assert (r.json()["llm_key_id"], r.json()["llm_model"]) == (other["id"], "deepseek-v4-pro")
    r = await follow(test_command=None)                           # 显式 null：这一轮不跑测试
    assert r.json()["test_command"] is None
    turns = await _turns(db_session, task_id)
    assert [t.llm_model for t in turns] == ["deepseek-flash", "deepseek-flash", "deepseek-chat",
                                            "deepseek-v4-pro", "deepseek-v4-pro"]

    # 别人的 key：和不存在一样
    bob = await jwt_headers(anon_client, "bob")
    bobs = await add(anon_client, bob)
    r = await follow(llm_key_id=bobs["id"])
    assert r.status_code == 422


async def test_model_without_key_is_422(client, db_session):
    task = await _create(client)
    await _set(db_session, task["id"], status=TaskStatus.SUCCEEDED)
    r = await client.post(f"/tasks/{task['id']}/turns", json={"prompt": "p", "llm_model": "deepseek-chat"})
    assert r.status_code == 422
    assert len(await _turns(db_session, task["id"])) == 1


# ⑧ ⑨ --------------------------------------------------------------------------------------------

async def _reopen_and_expire(client, db_session, engine, *, attempt: int, turn_start_attempt: int):
    """造一个第 N 轮正在跑、租约已过期的任务。"""
    task = await _create(client)
    await _set(db_session, task["id"], status=TaskStatus.RUNNING, attempt=attempt, turn=3,
               turn_start_attempt=turn_start_attempt, worker_id="worker-a",
               lease_expires_at=func.now() - timedelta(seconds=5))
    async with async_sessionmaker(engine)() as s:
        return task["id"], await claiming.reap_expired(s, max_attempts=3)


async def test_attempt_cap_counts_only_this_turn(client, db_session, engine):
    # attempt 已经是 7（前两轮用掉了 1–6），但这一轮才执行了 1 次：放回队列
    task_id, reaped = await _reopen_and_expire(client, db_session, engine, attempt=7, turn_start_attempt=6)
    assert [r.status for r in reaped] == [TaskStatus.PENDING]


async def test_attempt_cap_reached_within_turn_is_dead(client, db_session, engine):
    task_id, reaped = await _reopen_and_expire(client, db_session, engine, attempt=9, turn_start_attempt=6)
    assert [r.status for r in reaped] == [TaskStatus.DEAD]
    ev = await db_session.scalar(select(TaskEvent).where(TaskEvent.task_id == task_id, TaskEvent.type == "dead"))
    assert ev.payload["turn_attempts"] == 3 and "这一轮执行了 3 次" in ev.message


async def test_zombie_from_previous_turn_is_fenced(client, db_session, engine):
    task = await _create(client)
    await _set(db_session, task["id"], status=TaskStatus.SUCCEEDED, attempt=1)
    assert (await client.post(f"/tasks/{task['id']}/turns", json={"prompt": "再来"})).status_code == 201

    # 追问后、认领前（PENDING）：挡住第 1 轮僵尸的是 status 条件
    async with async_sessionmaker(engine)() as s:
        assert await claiming.renew_lease(s, task["id"], attempt=1) is False
        assert await write_result(s, task["id"], 1, success=False, message="late") is False

    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        claimed = await claiming.claim_skip_locked(s, "worker-b")
    assert claimed.attempt == 2

    # 重新认领后（RUNNING）：挡住它的是 attempt 条件——attempt 没有重置成 1，所以对不上
    async with async_sessionmaker(engine)() as s:
        assert await claiming.renew_lease(s, task["id"], attempt=1) is False
        assert await write_result(s, task["id"], 1, success=False, message="late") is False
    row = await db_session.get(Task, task["id"], populate_existing=True)
    assert (row.status, row.attempt, row.turn) == (TaskStatus.RUNNING, 2, 2)


# ⑩ ⑪ ⑫ worker 端到端 ------------------------------------------------------------------------------

@pytest.fixture
def factory(engine, monkeypatch, tmp_path):
    sm = async_sessionmaker(engine, expire_on_commit=False)
    patch_worker(monkeypatch, "SessionLocal", sm)
    monkeypatch.setattr(settings, "cancel_poll_interval", 0.05)
    monkeypatch.setitem(EXECUTORS, RoveExecutor.name,
                        RoveExecutor([sys.executable, str(FAKE_ROVE), "turns"], tmp_path, kill_grace=1))
    return sm


async def _claim(factory, worker: str) -> Task:
    async with factory() as db:
        task = await claiming.claim(db, worker, strategy="skip_locked")
    assert task is not None
    return task


async def _run(factory, worker: str) -> Task:
    task = await _claim(factory, worker)
    await asyncio.wait_for(execute_task(task, worker), 15)
    return task


async def _crash(factory, worker: str, *, checkpoints_before: int) -> Task:
    """认领、跑到假 Rove 卡住（写够 checkpoints_before 份检查点）后模拟 kill -9，再让租约过期、回收。"""
    task = await _claim(factory, worker)
    runner = asyncio.create_task(execute_task(task, worker))
    async with factory() as db:
        for _ in range(150):
            started = await db.scalar(select(func.count()).select_from(TaskEvent).where(
                TaskEvent.task_id == task.id, TaskEvent.attempt == task.attempt, TaskEvent.type == "run_started"))
            n = await db.scalar(select(func.count()).select_from(TaskEvent).where(
                TaskEvent.task_id == task.id, TaskEvent.attempt == task.attempt, TaskEvent.type == "checkpoint"))
            if started and n >= checkpoints_before:
                break
            await asyncio.sleep(0.1)
    await asyncio.sleep(0.3)   # 让假 Rove 走到 sleep（写完标记文件）
    runner.cancel()
    await asyncio.wait({runner})
    async with factory() as db:
        await db.execute(update(Task).where(Task.id == task.id)
                         .values(lease_expires_at=func.now() - timedelta(seconds=1)))
        await db.commit()
        assert [r.status for r in await claiming.reap_expired(db)] == [TaskStatus.PENDING]
    return task


async def _final_report(factory, task_id) -> dict:
    """最后一次 assistant_text：假 Rove 报的历史里的用户消息和 turns.log 的内容。"""
    async with factory() as db:
        ev = (await db.scalars(select(TaskEvent).where(TaskEvent.task_id == task_id,
                                                       TaskEvent.type == "assistant_text")
                               .order_by(TaskEvent.seq.desc()))).first()
        task = await db.get(Task, task_id)
    text = ev.payload["text"]
    users, log = text.removeprefix("users=").split(" log=")
    return {"status": task.status, "users": json.loads(users), "log": json.loads(log)}


async def _resumed(factory, task_id, attempt) -> dict:
    async with factory() as db:
        ev = await db.scalar(select(TaskEvent).where(TaskEvent.task_id == task_id, TaskEvent.attempt == attempt,
                                                     TaskEvent.type == "resumed"))
    return ev.payload


async def _start_conversation(client, factory) -> str:
    r = await client.post("/tasks", json={"title": "t", "prompt": "写 slugify", "executor_type": "rove"})
    task_id = r.json()["id"]
    await _run(factory, "worker-a")
    assert (await _final_report(factory, task_id))["status"] == TaskStatus.SUCCEEDED
    return task_id


async def test_second_turn_continues_history_and_workspace(client, factory):
    task_id = await _start_conversation(client, factory)
    assert (await client.post(f"/tasks/{task_id}/turns", json={"prompt": "下划线也转"})).status_code == 201

    second = await _run(factory, "worker-b")
    assert second.attempt == 2
    report = await _final_report(factory, task_id)
    assert report["status"] == TaskStatus.SUCCEEDED
    assert report["users"] == ["写 slugify", "下划线也转"]        # 第 1 轮的上下文接上了
    assert report["log"] == ["写 slugify", "下划线也转"]          # 第 1 轮写的文件还在
    assert (await _resumed(factory, task_id, 2))["follow_up"] is True


async def test_turn_crash_before_any_checkpoint_keeps_the_message(client, factory):
    task_id = await _start_conversation(client, factory)
    await client.post(f"/tasks/{task_id}/turns", json={"prompt": "CRASH_BEFORE_CKPT 改一下"})

    crashed = await _crash(factory, "worker-b", checkpoints_before=0)
    assert crashed.attempt == 2
    third = await _run(factory, "worker-c")
    assert third.attempt == 3
    # 最新检查点还是第 1 轮的（attempt 1 < 本轮第一个 attempt 2）→ 仍然带上这一轮的消息
    assert (await _resumed(factory, task_id, 3))["follow_up"] is True
    report = await _final_report(factory, task_id)
    assert report["status"] == TaskStatus.SUCCEEDED
    assert report["users"] == ["写 slugify", "CRASH_BEFORE_CKPT 改一下"]


async def test_turn_crash_after_checkpoint_does_not_repeat_the_message(client, factory):
    task_id = await _start_conversation(client, factory)
    await client.post(f"/tasks/{task_id}/turns", json={"prompt": "CRASH_AFTER_CKPT 改一下"})

    await _crash(factory, "worker-b", checkpoints_before=1)
    await _run(factory, "worker-c")
    # 最新检查点是这一轮 attempt 2 写的 → 普通恢复，不带 follow_up
    assert (await _resumed(factory, task_id, 3))["follow_up"] is False
    report = await _final_report(factory, task_id)
    assert report["status"] == TaskStatus.SUCCEEDED
    assert report["users"] == ["写 slugify", "CRASH_AFTER_CKPT 改一下"]   # 只出现一次
