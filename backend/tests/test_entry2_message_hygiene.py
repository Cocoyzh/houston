"""入口② 的 message 没有清洗：异常消息原样写进 task_events.message（外部 review 第 2 条）。

repo.py 把 git 的 stderr（来自远端服务器，不可信）拼进异常消息；NUL 在 UTF-8 里合法，
decode(errors="replace") 不会去掉它，而 PG 的 text 列存不了 NUL。
顺延（2026-11-23）：修法定为"出口统一清洗"，在 TaskEvent 上做模型层校验，不在各来源处打补丁。
S4-D2 修复：app/models/task_event.py 的 @validates，strict xfail 去掉，本测试转为回归测试。
"""

from app.models.task import TaskStatus
from app.worker.repo import CheckoutRejected
from tests.test_failure_events import _seed_running, _terminal_event, run_with, worker_db  # noqa: F401


async def test_nul_in_exception_message_does_not_strand_task(engine, db_session, worker_db, monkeypatch):
    task = await _seed_running(db_session)
    await run_with(monkeypatch, task, CheckoutRejected("git fetch rejected: remote: evil\x00tail"))
    status, event = await _terminal_event(engine, task.id)
    assert status == TaskStatus.FAILED
    assert "\x00" not in (event.message or "")


async def test_nul_in_payload_is_scrubbed(engine, db_session):
    """jsonb 也不接受 \\u0000（psql 实测 unsupported Unicode escape sequence）：payload 的键和值都要清洗。"""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.models.task_event import TaskEvent
    from app.services.events import append_event

    task = await _seed_running(db_session)
    async with async_sessionmaker(engine)() as s:
        await append_event(
            s, task.id, attempt=1, type="error", message="m\x00",
            payload={"k\x00": ["v\x00", {"n": "x\x00y"}], "num": 1},
        )
        await s.commit()
        payload = await s.scalar(select(TaskEvent.payload).where(TaskEvent.task_id == task.id))
    assert payload == {"k": ["v", {"n": "xy"}], "num": 1}
