"""S1-D1 竞态复现脚本：朴素认领下的两类竞态。

场景 dup：N 个 worker 抢 50 个任务，同一任务被重复执行，后写回的 worker 抛 InvalidTransitionError。
场景 cancel：worker 认领窗口内用户调用取消接口，接口返回 200，任务却被覆盖回 running 并执行完。

用法：
    uv run python scripts/race_claim.py                     # 场景 dup：5 个 worker、50 个任务、delay=0.05，跑 3 轮
    uv run python scripts/race_claim.py --delay 0 --runs 5  # 不放大窗口，看结果是否稳定
    uv run python scripts/race_claim.py --die-on-crash      # 模拟真实 worker：写回报错即退出
    uv run python scripts/race_claim.py --scenario cancel   # 场景 cancel

设计要点：
1. 只跑在测试库（agentrunner_test）上，每轮先 TRUNCATE，不碰开发库数据；
2. 认领用脚本内的 claim_naive_slow：与 claiming.claim_naive 逻辑一致，只在 SELECT 与 commit 之间
   插入 sleep 放大竞态窗口；执行与写回直接复用 app.worker.task.execute_task，不改 app/ 下任何代码；
3. 重复执行的度量是 task_events 里每个任务的 start 事件条数（INSERT 不会互相覆盖），
   而不是 tasks.attempt（读-改-写在 Python 里完成，两个 worker 都会写回 1）。
"""

import argparse
import asyncio
import logging
import os
import random
import sys
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

DEFAULT_DB_URL = "postgresql+asyncpg://agentrunner:agentrunner@localhost:54329/agentrunner_test"

# 必须在导入 app 之前设置：app.db.session 在导入时就用 settings.database_url 建好了 engine
_db_url = os.environ.get("RACE_DB_URL", DEFAULT_DB_URL)
os.environ["DATABASE_URL"] = _db_url

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import func, insert, select, update  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

import app.models  # noqa: E402,F401 确保所有表注册到 Base.metadata
from app.core.config import settings  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402
from app.models.task import Task, TaskStatus  # noqa: E402
from app.models.task_event import TaskEvent  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services import claiming  # noqa: E402
from app.services.state_machine import InvalidTransitionError  # noqa: E402
from app.worker.executors.base import ExecutionContext, ExecutionResult, Executor  # noqa: E402
from app.worker.executors.mock import MockExecutor  # noqa: E402
from app.worker.task import EXECUTORS, execute_task  # noqa: E402


class RandomDurationExecutor(Executor):
    """每次执行随机抽一个 step_delay，打破 N 个 worker 同时结束、同时写回的步调。

    不直接改共享 MockExecutor 实例的 step_delay：它被所有 worker 共用，并发改会互相覆盖。
    """

    name = "mock"

    def __init__(self, lo: float, hi: float) -> None:
        self.lo, self.hi = lo, hi

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        return await MockExecutor(step_delay=random.uniform(self.lo, self.hi)).run(ctx)


def make_slow_naive(delay: float, on_window=None):
    """与 claiming.claim_naive 相同的 SELECT → 改属性 → commit，只多了一个 sleep。

    on_window(task_id)：SELECT 之后、sleep 之前 await 的回调，用于在竞态窗口里插入"用户取消"；
    await 到它返回才继续认领，先后顺序由代码保证，而不是靠 sleep 时长碰运气。
    """

    async def claim_naive_slow(db: AsyncSession, worker_id: str) -> Task | None:
        stmt = (
            select(Task)
            .where(Task.status == TaskStatus.PENDING)
            .order_by(Task.created_at)
            .limit(1)
        )
        task = (await db.execute(stmt)).scalar_one_or_none()
        if task is None:
            return None

        # 竞态窗口：此刻其他 worker 也可能 SELECT 到同一行，用户也可能点了取消
        if on_window is not None:
            await on_window(task.id)
        if delay > 0:
            await asyncio.sleep(delay)

        claiming._set_running(task)
        await db.commit()
        await db.refresh(task)
        return task

    return claim_naive_slow


def make_slow_conditional(delay: float, on_window=None):
    """与 claiming.claim_conditional 相同的 SELECT 候选 → 条件 UPDATE，窗口位置与 make_slow_naive 一致。"""

    async def claim_conditional_slow(db: AsyncSession, worker_id: str) -> Task | None:
        candidate = (
            select(Task.id)
            .where(Task.status == TaskStatus.PENDING)
            .order_by(Task.created_at)
            .limit(1)
        )
        task_id = (await db.execute(candidate)).scalar_one_or_none()
        if task_id is None:
            return None

        if on_window is not None:
            await on_window(task_id)
        if delay > 0:
            await asyncio.sleep(delay)

        stmt = (
            update(Task)
            .where(Task.id == task_id, Task.status == TaskStatus.PENDING)
            .values(status=TaskStatus.RUNNING, attempt=Task.attempt + 1, started_at=func.now())
            .returning(Task)
        )
        task = (await db.execute(stmt)).scalar_one_or_none()
        await db.commit()
        return task

    return claim_conditional_slow


def make_slow_skip_locked(delay: float, on_window=None):
    """与 claiming.claim_skip_locked 相同的加锁 SELECT → UPDATE，sleep 放在持锁期间（加锁之后、commit 之前）。"""

    async def claim_skip_locked_slow(db: AsyncSession, worker_id: str) -> Task | None:
        candidate = (
            select(Task.id)
            .where(Task.status == TaskStatus.PENDING)
            .order_by(Task.created_at, Task.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        task_id = (await db.execute(candidate)).scalar_one_or_none()
        if task_id is None:
            await db.commit()
            return None

        if on_window is not None:
            await on_window(task_id)
        if delay > 0:
            await asyncio.sleep(delay)

        stmt = (
            update(Task)
            .where(Task.id == task_id, Task.status == TaskStatus.PENDING)
            .values(
                status=TaskStatus.RUNNING,
                attempt=Task.attempt + 1,
                started_at=func.now(),
                worker_id=worker_id,
                lease_expires_at=func.now() + timedelta(seconds=claiming.LEASE_SECONDS),
            )
            .returning(Task)
        )
        task = (await db.execute(stmt)).scalar_one()
        await db.commit()
        return task

    return claim_skip_locked_slow


SLOW_FACTORIES = {
    "naive": make_slow_naive,
    "conditional": make_slow_conditional,
    "skip_locked": make_slow_skip_locked,
}
STRATEGY = "naive"  # main() 按 --strategy 设置


def install_strategy(delay: float, on_window=None) -> None:
    claiming.STRATEGIES[STRATEGY] = SLOW_FACTORIES[STRATEGY](delay, on_window)


class RejectCounter(logging.Handler):
    """统计 worker 的 "write rejected" 日志条数：execute_task 现在会自己接住写回被拒，不再向外抛。"""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.count = 0

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage().startswith("write rejected"):
            self.count += 1


REJECTS = RejectCounter()
# 空转：认领返回 None，但库里仍有 pending（抢输了，或剩下的 pending 都被别人锁着）
IDLE = Counter()


async def rebuild_schema() -> None:
    """按当前 models 重建测试库表结构：create_all 不会给已存在的旧表补列。"""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)


async def reset_db(n_tasks: int) -> None:
    async with engine.begin() as conn:
        await conn.exec_driver_sql(
            "TRUNCATE task_events, usage_records, tasks, users RESTART IDENTITY CASCADE"
        )

    async with SessionLocal() as db:
        db.add(User(id=settings.dev_user_id, username="dev"))
        await db.flush()
        # 显式错开 created_at：同一事务里 server_default now() 全部相同，ORDER BY 会出现并列
        base = datetime.now(UTC)
        await db.execute(
            insert(Task),
            [
                {
                    "user_id": settings.dev_user_id,
                    "title": f"race-{i:02d}",
                    "prompt": "race test",
                    "created_at": base + timedelta(milliseconds=i),
                }
                for i in range(n_tasks)
            ],
        )
        await db.commit()


async def worker_loop(worker_id: str, crashes: list[str], die_on_crash: bool) -> None:
    """简化版 run_worker：没有信号处理，队列空了就退出。"""
    while True:
        async with SessionLocal() as db:
            task = await claiming.claim(db, worker_id, strategy=STRATEGY)
            # conditional 下 None 也可能是"抢输了"，队列里还有 pending 就继续抢，否则 worker 会提前退场
            if task is None:
                pending = (
                    await db.execute(select(func.count()).where(Task.status == TaskStatus.PENDING))
                ).scalar_one()
                if pending == 0:
                    return
                IDLE["idle"] += 1
                continue
        try:
            await execute_task(task, worker_id)
        except InvalidTransitionError as e:
            # 真实 worker 里这个异常不在 try 里（task.py 成功路径的 write_result），会一路抛出 run_worker，进程退出
            crashes.append(f"{worker_id} task={task.title}: {e}")
            if die_on_crash:
                return


async def report() -> dict:
    async with SessionLocal() as db:
        starts = (
            await db.execute(
                select(Task.title, func.count(TaskEvent.id))
                .join(TaskEvent, TaskEvent.task_id == Task.id)
                .where(TaskEvent.type == "start")
                .group_by(Task.title)
            )
        ).all()
        statuses = (await db.execute(select(Task.status, func.count()).group_by(Task.status))).all()
        attempts = (await db.execute(select(func.max(Task.attempt)))).scalar_one()

    per_task = dict(starts)
    dup_tasks = {t: c for t, c in per_task.items() if c > 1}
    return {
        "dup_tasks": len(dup_tasks),
        "extra_runs": sum(c - 1 for c in dup_tasks.values()),
        "max_starts": max(per_task.values(), default=0),
        "max_attempt": attempts,
        "statuses": {s.value: c for s, c in statuses},
    }


async def one_run(args: argparse.Namespace) -> tuple[dict, list[str]]:
    await reset_db(args.tasks)
    REJECTS.count = 0
    IDLE.clear()
    crashes: list[str] = []
    t0 = time.perf_counter()  # 单调时钟：只用来量间隔，不受系统时间调整影响
    await asyncio.gather(
        *(worker_loop(f"w{i}", crashes, args.die_on_crash) for i in range(args.workers))
    )
    elapsed = time.perf_counter() - t0
    stats = await report()
    stats["idle"] = IDLE["idle"]
    stats["elapsed"] = elapsed
    stats["throughput"] = args.tasks / elapsed
    return stats, crashes


async def report_cancel(cancel_ok: set) -> dict:
    async with SessionLocal() as db:
        rows = (await db.execute(select(Task.id, Task.status))).all()
        started = set(
            (await db.execute(select(TaskEvent.task_id).where(TaskEvent.type == "start").distinct())).scalars()
        )
    final = {tid: st for tid, st in rows}
    return {
        "cancel_ok": len(cancel_ok),
        # 取消接口返回 200，终态却不是 cancelled
        "resurrected": sum(1 for tid in cancel_ok if final[tid] != TaskStatus.CANCELLED),
        # 取消接口返回 200，之后仍然有 start 事件（on_window 被 await，认领 commit 一定晚于取消 commit）
        "executed": len(cancel_ok & started),
        "statuses": Counter(st.value for st in final.values()),
    }


async def one_run_cancel(args: argparse.Namespace) -> tuple[dict, list[str]]:
    """每个任务第一次被某个 worker SELECT 到时，调用一次真实的取消接口，等它返回后该 worker 才继续认领。"""
    # 延迟导入：app.main 导入时会配置 INFO 级日志，只在 cancel 场景需要它
    from app.main import app as api_app
    await reset_db(args.tasks)
    REJECTS.count = 0
    crashes: list[str] = []
    requested: set = set()
    cancel_ok: set = set()

    async with AsyncClient(transport=ASGITransport(app=api_app), base_url="http://race") as client:

        async def cancel(task_id) -> None:
            resp = await client.post(f"/tasks/{task_id}/cancel")
            if resp.status_code == 200:
                cancel_ok.add(task_id)

        async def on_window(task_id) -> None:
            if task_id not in requested:
                requested.add(task_id)
                await cancel(task_id)

        install_strategy(args.delay, on_window)
        await asyncio.gather(
            *(worker_loop(f"w{i}", crashes, args.die_on_crash) for i in range(args.workers))
        )

    return await report_cancel(cancel_ok), crashes


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scenario", choices=["dup", "cancel"], default="dup")
    parser.add_argument("--strategy", choices=list(SLOW_FACTORIES), default="naive")
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--tasks", type=int, default=50)
    parser.add_argument("--delay", type=float, default=0.05, help="SELECT 与 commit 之间的 sleep 秒数")
    parser.add_argument("--step-delay", type=float, default=0.01, help="MockExecutor 每步耗时下限（默认 0.3 太慢）")
    parser.add_argument(
        "--step-delay-max", type=float, default=0.05, help="每步耗时上限；等于 --step-delay 时执行时长固定"
    )
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--die-on-crash", action="store_true", help="写回报错时 worker 退出（与真实进程一致）")
    args = parser.parse_args()

    # 校验解析后的库名，而不是整串 URL：`.../agentrunner?x=_test` 这种 URL 字符串结尾是 _test，连的却是开发库
    db_name = make_url(_db_url).database or ""
    if not db_name.endswith("_test"):
        sys.exit(f"拒绝运行：脚本会 drop_all + TRUNCATE，只允许测试库。当前库名 {db_name!r}")

    global STRATEGY
    STRATEGY = args.strategy
    install_strategy(args.delay)
    logging.getLogger("app.worker").addHandler(REJECTS)
    EXECUTORS["mock"] = RandomDurationExecutor(args.step_delay, max(args.step_delay, args.step_delay_max))

    print(
        f"scenario={args.scenario} strategy={args.strategy} workers={args.workers} tasks={args.tasks} delay={args.delay}s "
        f"step_delay=[{args.step_delay}, {max(args.step_delay, args.step_delay_max)}]s die_on_crash={args.die_on_crash}\n"
    )
    await rebuild_schema()
    for r in range(1, args.runs + 1):
        if args.scenario == "cancel":
            stats, crashes = await one_run_cancel(args)
            print(
                f"run {r}: 取消返回 200 的任务 {stats['cancel_ok']}/{args.tasks}，其中终态不是 cancelled "
                f"{stats['resurrected']}，取消后仍被执行 {stats['executed']} | 写回被拒 {REJECTS.count} 次，崩溃 {len(crashes)} 次 | "
                f"终态 {dict(stats['statuses'])}"
            )
            continue

        stats, crashes = await one_run(args)
        print(
            f"run {r}: 重复执行的任务 {stats['dup_tasks']}/{args.tasks}，多执行 {stats['extra_runs']} 次，"
            f"单任务最多 start {stats['max_starts']} 次 | max(attempt)={stats['max_attempt']} | "
            f"写回被拒 {REJECTS.count} 次，崩溃 {len(crashes)} 次 | 终态 {stats['statuses']}\n"
            f"        空转 {stats['idle']} 次 | 耗时 {stats['elapsed']:.2f}s，吞吐 {stats['throughput']:.1f} 任务/s"
        )
        if crashes:
            print(f"        e.g. {crashes[0]}")

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
