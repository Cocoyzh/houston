"""独立 Worker 进程入口：`uv run python -m app.worker.main`。

一个进程里两个常驻循环：
  - 认领循环：认领任务 (pending -> running) -> execute_task（app/worker/task.py）-> 空闲轮询
  - 回收循环：定时把租约过期的任务放回 pending 或判 DEAD（S4-D2）
  - 网络清理循环：删掉 worker 被 kill -9 时留下的沙箱网络（P0-3），只在 docker 沙箱配了代理时运行
单个任务内部（心跳、四方赛跑、写终态）见 task.py；各部分分别在 heartbeat.py、race.py、terminal.py、context.py。
"""

import asyncio
import contextlib
import logging
import random
import signal
import time
import uuid

from app.core.config import settings
from app.core.logging import setup_logging
from app.core.tracing import setup_tracing, shutdown_tracing
from app.db.session import SessionLocal
from app.services import claiming
from app.worker import workspace_gc
from app.worker.sandbox import DockerSandbox
from app.worker.task import SANDBOX, execute_task

logger = logging.getLogger("app.worker")

POLL_INTERVAL = 1.0  # 空闲轮询间隔（秒）
NETWORK_SWEEP_INTERVAL = 300.0


async def run_worker(worker_id: str | None = None) -> None:
    worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
    setup_logging("INFO")
    setup_tracing("agentrunner-worker")  # S5-D4：没配 OTEL_ENDPOINT 时什么都不做
    logger.info("worker %s started", worker_id)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    background = [
        asyncio.create_task(_reaper_loop(stop), name="reaper"),
        asyncio.create_task(_workspace_gc_loop(stop), name="workspace-gc"),
    ]
    if isinstance(SANDBOX, DockerSandbox) and SANDBOX.proxy_container is not None:
        background.append(asyncio.create_task(_network_sweep_loop(SANDBOX, stop), name="network-sweep"))
    elif isinstance(SANDBOX, DockerSandbox):
        logger.warning("没配 SANDBOX_PROXY_CONTAINER：沙箱一律断网，真实 Rove 连不上模型")
    try:
        await _claim_loop(worker_id, stop, loop)
    finally:
        # 正常关停时 stop 已经 set，后台循环会在下一次等待时自己退出；cancel 是为了不在一次慢操作上干等
        for t in background:
            t.cancel()
        for t in background:
            with contextlib.suppress(asyncio.CancelledError):
                await t
        # 手上的任务已经跑完（SIGTERM 只是 stop.set()），把 Batch 队列里最后几秒的 span 发出去再退出
        shutdown_tracing()
    logger.info("worker %s stopped", worker_id)


async def _claim_loop(worker_id: str, stop: asyncio.Event, loop: asyncio.AbstractEventLoop) -> None:
    while not stop.is_set():
        claim_sent = loop.time()  # 租约的本地截止时间从认领请求发出时算起（见 heartbeat.run_heartbeat）
        claim_start_ns = time.time_ns()  # S5-D4：claim span 的起止。span 要墙上时钟，loop.time() 是单调时钟
        try:
            async with SessionLocal() as db:
                task = await claiming.claim(db, worker_id, strategy="skip_locked")
        except Exception:
            logger.exception("claim error, retrying")
            await asyncio.sleep(POLL_INTERVAL)
            continue

        claim_end_ns = time.time_ns()

        if task is None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=POLL_INTERVAL)
            continue

        # 第二层防护（兜底）：任何单个任务的意外异常都不能带走整个循环。
        # logger.exception 打出完整 traceback，bug 依然可见，只是不再杀死进程。
        # 只接 Exception：CancelledError / KeyboardInterrupt 属于 BaseException，关停流程不受影响。
        try:
            await execute_task(task, worker_id, lease_since=claim_sent,
                               claimed_ns=(claim_start_ns, claim_end_ns))
        except Exception:
            logger.exception("task_id=%s crashed in worker loop, continuing", task.id)


async def _reaper_loop(stop: asyncio.Event) -> None:
    """S4-D2：每个 worker 进程一个回收循环，跟着进程走，和手上有没有任务无关。

    必须是独立的 asyncio task，不能放进认领循环：执行一个长任务的十分钟里，认领循环停在 execute_task 上。
    只能轮询：租约过期不是一个事件，而是"该发生的续租没有发生"，死掉的 worker 发不出任何通知。
    """
    while not stop.is_set():
        try:
            async with SessionLocal() as db:
                reaped = await claiming.reap_expired(db)
            for r in reaped:
                logger.warning(
                    "reaped task_id=%s attempt=%s outcome=%s", r.task_id, r.attempt, r.status.value
                )
        except Exception:
            # 和看门狗一样：查询失败不能让循环退出。回收器悄悄退出的话，以后没人回收任务，也没有任何报错
            logger.exception("reaper round failed, retrying next round")
        # 抖动：多个 worker 同时启动时，回收轮次不要对齐成一起查库
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(
                stop.wait(), timeout=settings.reaper_interval * random.uniform(0.5, 1.5)
            )


async def _workspace_gc_loop(stop: asyncio.Event) -> None:
    """P0.5：定时清理磁盘（见 workspace_gc）。多个 worker 共用一个 workspace_root 时一起清也无害：删除是幂等的。"""
    while not stop.is_set():
        try:
            for line in await workspace_gc.sweep_workspaces(settings.workspace_root):
                logger.info("workspace gc: %s", line)
        except Exception:
            logger.exception("workspace gc failed, retrying next round")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=settings.workspace_gc_interval * random.uniform(0.5, 1.5))


async def _network_sweep_loop(sandbox: DockerSandbox, stop: asyncio.Event) -> None:
    """启动时先清一次（上次崩溃留下的），之后定时清。多个 worker 同时删同一个网络无害：删除是幂等的。"""
    while not stop.is_set():
        try:
            await sandbox.sweep_networks()
        except Exception:
            logger.exception("network sweep failed, retrying next round")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=NETWORK_SWEEP_INTERVAL * random.uniform(0.5, 1.5))


if __name__ == "__main__":
    asyncio.run(run_worker())
