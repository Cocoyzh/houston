"""P0.5 B 批：每轮的产物、旧工作区清理、归档和删除、worker 的磁盘清理循环。

产物：
  ① patch 是到这一轮为止的全部改动，turn_patch 只有这一轮的；?turn=n 取第 n 轮的
  ② 这一轮写过检查点后挂了，重派的 attempt 不重拍这一轮的基线：挂之前改的文件仍在这一轮的 turn_patch 里
  ③ ?turn= 指向一轮没执行过的（排队时就取消了）→ 404，不能把上一轮的产物当成它的
旧工作区：
  ④ 新 attempt 开始时删掉用不到的工作区和基线，留下最新检查点所在的那份；产物和日志留着
归档和删除：
  ⑤ 归档：列表默认不显示、?archived=true 只看归档的；再归档不刷新时间；没结束的 409；归档的不能追问
  ⑥ 删除：轮次、事件、检查点跟着删，用量记录留下（task_id 置空）；没结束的 409
磁盘清理循环：
  ⑦ 删掉已删除任务的目录、已归档任务的工作区（产物留着）；不碰别的任务和不是任务 ID 的目录
  ⑧ 数据库里一个都查不到时不删（疑似连错库）
  ⑨ 和取消归档抢同一行：等它提交后重新判断，已经不是归档状态就不删
"""

import asyncio
import uuid

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_checkpoint import TaskCheckpoint
from app.models.task_event import TaskEvent
from app.models.task_turn import TaskTurn
from app.models.usage_record import UsageRecord
from app.worker import workspace_gc
from tests.test_turns import _crash, _create, _run, _set, _start_conversation, factory  # noqa: F401 factory 是 fixture
from tests.worker_patch import patch_worker


@pytest.fixture(autouse=True)
def _root(monkeypatch, tmp_path):
    # api 读产物用 settings.workspace_root，worker（factory）用 tmp_path：指向同一个地方
    monkeypatch.setattr(settings, "workspace_root", tmp_path)


async def _artifact(client, task_id, name, turn=None):
    params = {} if turn is None else {"turn": turn}
    return await client.get(f"/tasks/{task_id}/artifacts/{name}", params=params)


def _added(patch: str) -> list[str]:
    return [line[1:] for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++")]


# ① ② ③ ④ -----------------------------------------------------------------------------------------

async def test_patch_is_cumulative_turn_patch_is_this_turn(client, factory, tmp_path):
    task_id = await _start_conversation(client, factory)
    await client.post(f"/tasks/{task_id}/turns", json={"prompt": "下划线也转"})
    await _run(factory, "worker-b")

    assert _added((await _artifact(client, task_id, "patch")).text) == ["写 slugify", "下划线也转"]
    assert _added((await _artifact(client, task_id, "turn_patch")).text) == ["下划线也转"]
    assert _added((await _artifact(client, task_id, "turn_patch", turn=2)).text) == ["下划线也转"]
    # 第 1 轮：patch 和 turn_patch 一样，都只有第 1 轮的
    assert _added((await _artifact(client, task_id, "patch", turn=1)).text) == ["写 slugify"]
    assert _added((await _artifact(client, task_id, "turn_patch", turn=1)).text) == ["写 slugify"]
    assert (await _artifact(client, task_id, "patch", turn=3)).status_code == 404
    assert (await _artifact(client, task_id, "patch", turn=0)).status_code == 422

    # 第 3 轮开始时：第 2 轮的基线用不到了
    await client.post(f"/tasks/{task_id}/turns", json={"prompt": "再加个测试"})
    await _run(factory, "worker-c")
    task_dir = tmp_path / task_id
    assert not (task_dir / "turn-2.git").exists() and (task_dir / "turn-3.git").is_dir()
    assert _added((await _artifact(client, task_id, "turn_patch", turn=3)).text) == ["再加个测试"]


async def test_turn_baseline_survives_a_crash_within_the_turn(client, factory, tmp_path):
    task_id = await _start_conversation(client, factory)
    await client.post(f"/tasks/{task_id}/turns", json={"prompt": "CRASH_AFTER_CKPT 改一下"})
    await _crash(factory, "worker-b", checkpoints_before=1)   # attempt 2 改了 wip.txt、写了检查点后挂了
    await _run(factory, "worker-c")                           # attempt 3 从 attempt 2 的检查点接着

    turn_patch = (await _artifact(client, task_id, "turn_patch", turn=2)).text
    assert "b/wip.txt" in turn_patch                          # attempt 2 改的，在这一轮的 patch 里
    assert "b/turns.log" in turn_patch and "写 slugify" not in _added(turn_patch)

    # ④ attempt 3 开始时：attempt 1 的工作区和基线删掉（最新检查点在 attempt 2），产物和日志留着
    names = sorted(p.name for p in (tmp_path / task_id).iterdir())
    assert "1" not in names and "1.git" not in names
    assert {"1.artifacts", "1.stderr.log", "2", "2.git", "3", "3.git", "turn-2.git"} <= set(names)


async def test_turn_that_never_ran_has_no_artifacts(client, db_session, factory):
    task_id = await _start_conversation(client, factory)
    await client.post(f"/tasks/{task_id}/turns", json={"prompt": "第 2 轮"})
    await client.post(f"/tasks/{task_id}/cancel")             # 还在排队就取消：第 2 轮一个 attempt 都没有
    await client.post(f"/tasks/{task_id}/turns", json={"prompt": "第 3 轮"})
    await _run(factory, "worker-b")

    assert (await _artifact(client, task_id, "patch", turn=2)).status_code == 404
    assert (await _artifact(client, task_id, "patch", turn=3)).status_code == 200
    assert (await _artifact(client, task_id, "patch", turn=1)).status_code == 200


# ⑤ ⑥ -------------------------------------------------------------------------------------------

async def test_archive(client, db_session):
    task = await _create(client)
    assert (await client.post(f"/tasks/{task['id']}/archive")).status_code == 409   # pending
    await _set(db_session, task["id"], status=TaskStatus.SUCCEEDED)

    r = await client.post(f"/tasks/{task['id']}/archive")
    assert r.status_code == 200 and r.json()["archived_at"] is not None
    again = await client.post(f"/tasks/{task['id']}/archive")
    assert again.json()["archived_at"] == r.json()["archived_at"]

    assert [t["id"] for t in (await client.get("/tasks")).json()["items"]] == []
    assert [t["id"] for t in (await client.get("/tasks", params={"archived": True})).json()["items"]] == [task["id"]]
    assert (await client.post(f"/tasks/{task['id']}/turns", json={"prompt": "p"})).status_code == 409

    r = await client.post(f"/tasks/{task['id']}/unarchive")
    assert r.json()["archived_at"] is None
    assert (await client.post(f"/tasks/{task['id']}/turns", json={"prompt": "p"})).status_code == 201


async def test_delete_keeps_usage(client, db_session):
    task = await _create(client)
    assert (await client.delete(f"/tasks/{task['id']}")).status_code == 409             # pending
    await _set(db_session, task["id"], status=TaskStatus.FAILED, attempt=1, event_seq=1)
    db_session.add(TaskEvent(task_id=task["id"], attempt=1, seq=1, type="log", message="m"))
    db_session.add(TaskCheckpoint(task_id=task["id"], attempt=1, seq=1, step=0, data=b"{}", sha256="0" * 64))
    db_session.add(UsageRecord(user_id=settings.dev_user_id, task_id=task["id"], attempt=1, model="m", calls=1,
                               input_tokens=10, cache_read_tokens=0, cache_write_tokens=0, output_tokens=5))
    await db_session.commit()

    assert (await client.delete(f"/tasks/{task['id']}")).status_code == 204
    assert (await client.get(f"/tasks/{task['id']}")).status_code == 404
    for model in (TaskTurn, TaskEvent, TaskCheckpoint):
        assert await db_session.scalar(select(func.count()).select_from(model)) == 0, model
    usage = (await db_session.scalars(select(UsageRecord))).all()
    assert [(u.task_id, u.input_tokens) for u in usage] == [(None, 10)]


# ⑦ ⑧ ⑨ ------------------------------------------------------------------------------------------

@pytest.fixture
def gc_db(engine, monkeypatch):
    sm = async_sessionmaker(engine, expire_on_commit=False)
    patch_worker(monkeypatch, "SessionLocal", sm)
    return sm


def _lay_out(task_dir, attempts=(1,)):
    for a in attempts:
        (task_dir / str(a) / ".houston-env").mkdir(parents=True)
        (task_dir / f"{a}.git").mkdir()
        (task_dir / f"{a}.artifacts").mkdir()
        (task_dir / f"{a}.artifacts" / "patch.diff").write_text("diff")
        (task_dir / f"{a}.stderr.log").write_text("")
    (task_dir / "turn-2.git").mkdir()


async def test_gc_removes_deleted_and_archived(client, db_session, gc_db, tmp_path):
    kept, archived = await _create(client), await _create(client)
    await _set(db_session, archived["id"], status=TaskStatus.SUCCEEDED, archived_at=func.now())
    gone = uuid.uuid4()
    for tid in (kept["id"], archived["id"], gone):
        _lay_out(tmp_path / str(tid), attempts=(1, 2))
    (tmp_path / "_pytest").mkdir()

    done = await workspace_gc.sweep_workspaces(tmp_path)

    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(["_pytest", kept["id"], archived["id"]])
    assert len(list((tmp_path / kept["id"]).iterdir())) == 9                     # 没动
    assert sorted(p.name for p in (tmp_path / archived["id"]).iterdir()) == \
        ["1.artifacts", "1.stderr.log", "2.artifacts", "2.stderr.log"]          # 只剩产物和日志
    assert any(line.startswith(f"deleted {gone}") for line in done)


async def test_gc_refuses_when_nothing_is_in_the_database(gc_db, tmp_path):
    for _ in range(5):
        _lay_out(tmp_path / str(uuid.uuid4()))
    assert await workspace_gc.sweep_workspaces(tmp_path) == []
    assert len(list(tmp_path.iterdir())) == 5


async def test_gc_waits_for_unarchive_and_rechecks(client, db_session, gc_db, engine, tmp_path):
    task = await _create(client)
    await _set(db_session, task["id"], status=TaskStatus.SUCCEEDED, archived_at=func.now())
    _lay_out(tmp_path / task["id"])

    # 模拟取消归档的事务：改了、还没提交，手里拿着行锁
    async with engine.connect() as conn:
        tx = await conn.begin()
        await conn.execute(update(Task).where(Task.id == uuid.UUID(task["id"])).values(archived_at=None))
        sweep = asyncio.create_task(workspace_gc.sweep_workspaces(tmp_path))
        await asyncio.sleep(0.5)
        assert not sweep.done(), "清理循环没有等行锁"
        waiting = await conn.scalar(text(
            "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE '%FOR UPDATE%'"
        ))
        assert waiting == 1
        await tx.commit()
    assert await asyncio.wait_for(sweep, 5) == []
    assert (tmp_path / task["id"] / "1" / ".houston-env").is_dir()               # 已经不是归档状态：不删
