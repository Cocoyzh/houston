"""交给执行器的"手柄"：写事件（emit）和存取检查点。

执行器通过 ExecutionContext 拿到这些闭包，不直接碰数据库。
S4-D5 起每次写库一个新的短 session、连接类错误重试（db_retry.run_db）。
"""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import SessionLocal
from app.models.task import Task
from app.models.task_turn import TaskTurn
from app.services.checkpoints import Checkpoint, latest_checkpoint, save_checkpoint
from app.services.events import FencedOut, append_event
from app.services.llm_access import LlmAccess, new_token, store_token
from app.services.notify import notify_task, publish_stream
from app.services.usage import UsageTotals, record_usage
from app.worker.db_retry import run_db


def emit_factory(task_id: uuid.UUID, attempt: int, give_up=None):
    """生成绑定当前任务上下文的异步闭包：每条事件独立 commit，保证实时可见且崩溃不丢日志。

    S4-D5：每次一个新 session、连接类错误重试（db_retry）；带 fencing，任务不归我了就抛 FencedOut。
    give_up 只给赛跑外的调用（开始事件）用；交给执行器的 emit 不传，一直重试到被赛跑取消（db_retry 的 A5）。
    重试的代价：COMMIT 发出去了、回复丢了时，这条事件会写两遍（seq 不同）。日志重复一条，接受。
    """

    async def emit(event_type: str, message: str, payload: dict[str, Any] | None = None) -> None:
        async def op(s: AsyncSession) -> None:
            await append_event(
                s, task_id, attempt=attempt, type=event_type, message=message, payload=payload, fenced=True
            )
            await s.commit()

        await run_db(SessionLocal, op, what=f"emit {event_type} task_id={task_id}", give_up=give_up)
        await notify_task(task_id)  # commit 之后才发：读者被叫醒时一定看得到这条

    return emit


def stream_delta_factory(task_id: uuid.UUID, attempt: int):
    """生成临时流式增量闭包（不落库，经 Redis 推给当前在线的 SSE 前端）。"""

    async def stream_delta(event_type: str, delta: str) -> None:
        await publish_stream(task_id, attempt, event_type, delta)

    return stream_delta


def checkpoint_factory(task_id: uuid.UUID, attempt: int):
    """S4-D3：生成绑定当前任务的检查点存取闭包。S4-D5 起和 emit 一样每次一个新 session、断连重试。

    save 重试的代价：提交结果不明时重做，ON CONFLICT DO NOTHING 返回 0 行，这一份会被报成 stored=false
    （其实存进去了）。只影响事件里的说法，恢复时照样用得上它，接受。
    """

    async def save(seq: int, step: int, data: bytes, sha256: str) -> bool:
        async def op(s: AsyncSession) -> bool:
            ok = await save_checkpoint(s, task_id, attempt=attempt, seq=seq, step=step, data=data, sha256=sha256)
            await s.commit()  # 马上提交：INSERT 对 tasks 行加了 FOR SHARE，拖着会挡住回收器和终态写回
            return ok

        return await run_db(SessionLocal, op, what=f"save checkpoint task_id={task_id} seq={seq}")

    async def load() -> Checkpoint | None:
        async def op(s: AsyncSession) -> Checkpoint | None:
            return await latest_checkpoint(s, task_id, before_attempt=attempt)  # 只读，session 关闭时结束事务

        return await run_db(SessionLocal, op, what=f"load checkpoint task_id={task_id}")

    return save, load


async def load_turn_prompt(task_id: uuid.UUID, turn: int, give_up=None) -> str:
    """多轮对话（P0.5）：第 turn 轮用户说的话。行是追问接口和任务状态在同一个事务里写的，认领到就一定在。"""

    async def op(s: AsyncSession) -> str:
        return (await s.execute(
            select(TaskTurn.prompt).where(TaskTurn.task_id == task_id, TaskTurn.turn == turn)
        )).scalar_one()

    return await run_db(SessionLocal, op, what=f"load turn prompt task_id={task_id} turn={turn}", give_up=give_up)


def usage_factory(task_id: uuid.UUID, attempt: int):
    """S5-D5：生成绑定当前任务的用量上报闭包。断连重试可以放心重做：写入取最大值，做几次结果都一样。"""

    async def record(model: str, totals: UsageTotals) -> None:
        async def op(s: AsyncSession) -> None:
            await record_usage(s, task_id, attempt=attempt, model=model, totals=totals)
            await s.commit()

        await run_db(SessionLocal, op, what=f"record usage task_id={task_id} model={model}")

    return record


async def issue_llm_access(task: Task, give_up=None) -> LlmAccess | None:
    """P0：给这个 attempt 签发访问 LLM 代理的凭证。断连重试写的是同一个凭证，做几次都一样。"""
    if task.llm_model is None:
        return None
    token = new_token(task.id, task.attempt)

    async def op(s: AsyncSession) -> bool:
        ok = await store_token(s, task.id, task.attempt, token)
        await s.commit()
        return ok

    if not await run_db(SessionLocal, op, what=f"issue llm token task_id={task.id}", give_up=give_up):
        raise FencedOut(f"task {task.id} no longer belongs to attempt {task.attempt}")
    return LlmAccess(token=token, model=task.llm_model, fast_model=task.llm_fast_model)
