"""执行单个任务：从认领到写完终态。

读的顺序：execute_task（心跳的生命周期 + 两种"不归我了"的收尾）
       → run_and_record（开始事件 → 四方赛跑 → 按结局写终态）
       → finish（赛跑外的写终态，租约丢了才放弃）。
文件末尾是执行器注册表的装配。
"""

import asyncio
import logging

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from app.core.config import settings
from app.core.tracing import context_from, tracer
from app.db.session import SessionLocal
from app.models.task import Task
from app.services.events import FencedOut
from app.worker.context import (
    checkpoint_factory,
    emit_factory,
    issue_llm_access,
    load_turn_prompt,
    stream_delta_factory,
    usage_factory,
)
from app.worker.db_retry import DbGaveUp, run_db
from app.worker.executors.base import ExecutionContext, Executor
from app.worker.executors.mock import MockExecutor
from app.worker.executors.pi import PiExecutor
from app.worker.executors.rove import RoveExecutor
from app.worker.failures import Failure, FailureKind, classify_exception
from app.worker.heartbeat import run_heartbeat
from app.worker.race import Stopped, cancel_and_wait, run_until_stopped
from app.worker.sandbox import DockerSandbox, LocalSandbox, Sandbox
from app.worker.terminal import write_cancelled, write_result, write_timed_out

logger = logging.getLogger("app.worker")


async def execute_task(
    task: Task,
    worker_id: str,
    lease_since: float | None = None,
    claimed_ns: tuple[int, int] | None = None,
) -> None:
    """S5-D4：一次执行（一个 attempt）一个 task.execute span，父亲是任务行里记的 POST span。

    重派的每个 attempt 读到的是同一个 trace_context，所以都并排挂在同一个 POST 下面。
    trace_context 为 NULL（没启用追踪、老任务）或内容坏了，task.execute 就是一棵新树的根，任务照常执行。

    claimed_ns：认领那条 SQL 的起止（墙上时钟，纳秒）。认领时还不知道是哪个任务、读不到 trace_context，
    所以 claim span 只能事后补：拿到任务、开了 task.execute 之后，用记下的起止时间补一个子 span。
    task.execute 也从认领开始算，claim 才落在它的时间范围里面。
    """
    attributes = {
        "task.id": str(task.id),
        "task.attempt": task.attempt,
        "task.executor": task.executor_type,
        "worker.id": worker_id,
    }
    with tracer.start_as_current_span(
        "task.execute",
        context=context_from(task.trace_context),
        start_time=claimed_ns[0] if claimed_ns else None,
        attributes=attributes,
    ):
        if claimed_ns is not None:
            tracer.start_span("claim", start_time=claimed_ns[0]).end(end_time=claimed_ns[1])
        await _execute_task(task, worker_id, lease_since)


def _record_outcome(outcome: str, *, error: bool, written: bool | None = None) -> None:
    """在 task.execute 上记下这次执行的结局。在 execute_task 的同一个协程里调用，当前 span 就是 task.execute。

    written=False：想写终态但被 fencing 挡下了（任务已被取消 / 重派），结局以数据库为准。
    """
    span = trace.get_current_span()
    span.set_attribute("task.outcome", outcome)
    if written is not None:
        span.set_attribute("task.terminal_written", written)
    if error:
        span.set_status(Status(StatusCode.ERROR, outcome))


async def _execute_task(task: Task, worker_id: str, lease_since: float | None = None) -> None:
    """执行单个任务，心跳覆盖全程：赛跑、赛跑后停沙箱（取消/超时时要十几秒）、写终态。

    心跳只放在赛跑里的话，赢家一定，它就跟着被停掉，清理期间没人续租；清理超过 TTL，
    任务会在容器还没停干净时被回收重派，新旧两个容器同时在跑。
    lease_since：认领请求发出的时刻（loop.time()），见 heartbeat.run_heartbeat。不传就用现在，会把截止时间估晚一点。

    S4-D5 起不再有贯穿全程的 session：每次写库各开一个新的短 session（db_retry.run_db）。
    共用一个长 session 时，emit 撞上一次断连，这个 session 就进了"必须先 rollback"的状态，
    入口②用它写 FAILED 又抛 PendingRollbackError，异常逃出去，任务卡在 RUNNING 等回收（tests/test_db_resilience.py）。

    两种"不归我了"在这里收口，都不写任何东西：
      - FencedOut：emit 被数据库挡下（任务已被重派 / 回收 / 判 DEAD）。执行已经因为这个异常停了、沙箱已停
      - DbGaveUp：赛跑外的写库（开始事件、写终态）重试到租约丢了也没写成，结局交给回收器
    """
    loop = asyncio.get_running_loop()
    lease_lost = asyncio.Event()
    hb_t = asyncio.create_task(
        run_heartbeat(task.id, task.attempt, lease_lost, loop.time() if lease_since is None else lease_since),
        name=f"heartbeat-{task.id}",
    )
    try:
        executor = EXECUTORS.get(task.executor_type)
        if executor is None:
            await finish(
                lease_lost,
                lambda s: write_result(
                    s,
                    task.id,
                    task.attempt,
                    success=False,
                    message=f"unknown executor: {task.executor_type}",
                    # 入口①：API 收下了 worker 不认识的执行器，是部署/配置问题，同类任务都会失败
                    failure=Failure(FailureKind.CONFIG, "unknown_executor",
                                    {"executor_type": task.executor_type}),
                ),
            )
            _record_outcome("failed", error=True)
            return
        await run_and_record(executor, task, worker_id, lease_lost)
    except FencedOut:
        logger.warning(
            "task_id=%s attempt=%s fenced out on emit: task no longer mine, execution stopped, nothing written",
            task.id, task.attempt,
        )
        _record_outcome("fenced_out", error=True)
    except DbGaveUp as e:
        logger.warning("task_id=%s attempt=%s %s; leaving it to the reaper", task.id, task.attempt, e)
        _record_outcome("db_gave_up", error=True)
    finally:
        # 写完终态（或者放弃）才停心跳；自己被取消时也要等心跳结束，不留后台协程
        await cancel_and_wait(hb_t)


async def run_and_record(executor: Executor, task: Task, worker_id: str, lease_lost: asyncio.Event) -> None:
    """跑任务并记下结局：开始事件 → 四方赛跑 → 按赢家写终态（入口②③、取消、超时），租约丢了什么都不写。"""
    save_ckpt, load_ckpt = checkpoint_factory(task.id, task.attempt)
    ctx = ExecutionContext(
        task_id=task.id,
        attempt=task.attempt,
        title=task.title,
        prompt=task.prompt,
        emit=emit_factory(task.id, task.attempt),  # 赛跑里用：不自己放弃
        stream_delta=stream_delta_factory(task.id, task.attempt),
        test_command=task.test_command,
        repo_url=task.repo_url,
        commit_sha=task.commit_sha,
        save_checkpoint=save_ckpt,
        load_checkpoint=load_ckpt,
        # 选了 key 的任务由代理记用量（P0）：沙箱自己报的数可以少报，两边都记又会算两遍
        record_usage=usage_factory(task.id, task.attempt) if task.llm_model is None else None,
        turn=task.turn,
        turn_first_attempt=task.turn_start_attempt + 1,
    )
    logger.info("claimed task_id=%s attempt=%s", task.id, task.attempt)
    # 开始事件在赛跑之前：没人会取消它，数据库一直连不上时要靠租约放弃
    start = emit_factory(task.id, task.attempt, give_up=lease_lost.is_set)
    await start("start", f"worker={worker_id} 开始执行（attempt={task.attempt}）")
    ctx.llm = await issue_llm_access(task, give_up=lease_lost.is_set)
    if task.turn > 1:
        ctx.follow_up = await load_turn_prompt(task.id, task.turn, give_up=lease_lost.is_set)

    try:
        result = await run_until_stopped(executor, ctx, lease_lost)
    except FencedOut:
        raise  # 不是执行失败：任务不归我了，交给 execute_task 收口，不写 FAILED
    except Exception as e:
        logger.exception("task_id=%s execution failed", task.id)
        trace.get_current_span().record_exception(e)
        await finish(
            lease_lost,
            lambda s: write_result(
                s,
                task.id,
                task.attempt,
                success=False,
                message=f"{type(e).__name__}: {e}",
                failure=classify_exception(e),  # 入口②：没经过执行器的分类，只能看异常类型
            ),
        )
        _record_outcome("failed", error=True)
        return

    if result is Stopped.LEASE_LOST:
        # 执行已退出、沙箱已停。任务的结局归新持有者（或回收器），这里什么都不写
        logger.warning(
            "execution stopped after lease lost task_id=%s attempt=%s: sandbox cleaned, no terminal write",
            task.id, task.attempt,
        )
        _record_outcome("lease_lost", error=True)
        return

    if isinstance(result, Stopped):
        # 看门狗或超时赢了，执行已退出、沙箱已停
        if result is Stopped.CANCELLED:
            written = await finish(lease_lost, lambda s: write_cancelled(s, task.id, task.attempt))
        else:
            written = await finish(lease_lost, lambda s: write_timed_out(s, task.id, task.attempt))
        if written:
            logger.info("%s task_id=%s", result.value, task.id)
        # 取消是用户要的结果，不算错误；超时算
        _record_outcome(result.value, error=result is not Stopped.CANCELLED, written=written)
        return

    # 入口③：执行器正常返回，分类由执行器（翻译层）给出
    # fencing 被拒（已取消、已被重派）只放弃本次写回，不抛：_write_terminal 已记 stale_write_rejected
    written = await finish(
        lease_lost,
        lambda s: write_result(
            s,
            task.id,
            task.attempt,
            success=result.success,
            message=result.message,
            failure=result.failure,
        ),
    )
    if written:
        logger.info("finished task_id=%s success=%s", task.id, result.success)
    _record_outcome("succeeded" if result.success else "failed", error=not result.success, written=written)


async def finish(lease_lost: asyncio.Event, write) -> bool:
    """赛跑外的写终态：断连就重试，租约丢了才放弃（抛 DbGaveUp）。没人会来取消它，只能自己看 lease_lost。"""
    return await run_db(SessionLocal, write, what="terminal write", give_up=lease_lost.is_set)


# ---------- 装配：执行器注册表 ----------


def _make_sandbox() -> Sandbox:
    if settings.sandbox == "local":
        logger.warning("sandbox=local：Rove 直接跑在宿主机上，没有隔离，只用于开发")
        return LocalSandbox()
    return DockerSandbox(
        settings.sandbox_image,
        workspace_root=settings.workspace_root,
        prefix=settings.sandbox_prefix,
        cpus=settings.sandbox_cpus,
        memory=settings.sandbox_memory,
        pids_limit=settings.sandbox_pids_limit,
        tmpfs_size=settings.sandbox_tmpfs_size,
        user=settings.sandbox_user,
        proxy_container=settings.sandbox_proxy_container,
        network_pool=settings.sandbox_network_pool,
    )


SANDBOX = _make_sandbox()


# 执行器注册表：新执行器（如 W3 的 RoveExecutor）在此注册一行，主循环无需修改
EXECUTORS: dict[str, Executor] = {
    MockExecutor.name: MockExecutor(),
    RoveExecutor.name: RoveExecutor(
        settings.rove_command,
        settings.workspace_root,
        settings.rove_kill_grace,
        sandbox=SANDBOX,
        artifact_max_bytes=settings.artifact_max_bytes,
        test_timeout=settings.test_timeout,
    ),
    PiExecutor.name: PiExecutor(
        settings.pi_command,
        settings.workspace_root,
        settings.rove_kill_grace,
        sandbox=SANDBOX,
        artifact_max_bytes=settings.artifact_max_bytes,
        test_timeout=settings.test_timeout,
    ),
}
