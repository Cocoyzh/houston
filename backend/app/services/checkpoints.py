"""步骤级检查点的存取（S4-D3）。

写：worker 每收到 Rove 的一个 checkpoint 事件就存一份（save_checkpoint）。
读：重派后新 attempt 开始前取上一次留下的最新一份（latest_checkpoint）。
两个函数都不 commit，由调用方决定事务边界；save_checkpoint 拿了行锁，调用方要马上 commit。
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# 每个 attempt 只留最近几份：恢复只用最新一份，多留的几份只为排查问题
KEEP_PER_ATTEMPT = 3

# INSERT 没有 WHERE，fencing 条件借 INSERT ... SELECT 表达：条件不成立时 SELECT 出 0 行，就插入 0 行。
# 条件和续租（claiming.renew_lease）一样：attempt 还是我的，而且任务还在 RUNNING。
#
# FOR SHARE 不能省（experiments/s4d3/checkpoint_fencing.py）：
#   不加锁时，"检查条件"到"提交"之间回收器可以把任务改回 PENDING，新 worker 读到的"最新检查点"
#   是旧的那份，旧 worker 提交后又冒出一份更新的、属于已被回收的 attempt。
#   外键检查给 tasks 行加的是 FOR KEY SHARE，只防删行和改主键，和回收器 UPDATE 拿的
#   FOR NO KEY UPDATE 不冲突，挡不住它。FOR SHARE 和它冲突：
#     - 我先锁住：回收器等我提交，回收前写的检查点在回收后一定读得到
#     - 回收器先改：我等它提交，然后按新版本重新判断 WHERE（已经不是 RUNNING），插入 0 行
# ON CONFLICT：同一个 seq 收到两次（不应发生）时不报错，返回 0 行。
_FENCED_INSERT = text("""
    INSERT INTO task_checkpoints (task_id, attempt, seq, step, data, sha256)
    SELECT id, attempt, :seq, :step, :data, :sha256
      FROM tasks
     WHERE id = :task_id AND attempt = :attempt AND status = 'RUNNING'
       FOR SHARE
    ON CONFLICT (task_id, attempt, seq) DO NOTHING
""")

_PRUNE = text("""
    DELETE FROM task_checkpoints
     WHERE task_id = :task_id AND attempt = :attempt AND seq <= :cutoff
""")

_LATEST = text("""
    SELECT attempt, seq, step, data, sha256
      FROM task_checkpoints
     WHERE task_id = :task_id AND attempt < :before_attempt
     ORDER BY attempt DESC, seq DESC
     LIMIT 1
""")


@dataclass(frozen=True)
class Checkpoint:
    attempt: int
    seq: int
    step: int
    data: bytes
    sha256: str


async def save_checkpoint(
    session: AsyncSession,
    task_id: uuid.UUID,
    *,
    attempt: int,
    seq: int,
    step: int,
    data: bytes,
    sha256: str,
) -> bool:
    """带 fencing 存一份检查点，并删掉本 attempt 里更早的。返回 False 表示没写进去：
    attempt 已经不是我的 / 任务不在 RUNNING（被回收、被取消、已终态），或者这个 seq 已经存过。
    """
    params = {"task_id": task_id, "attempt": attempt, "seq": seq}
    result = await session.execute(_FENCED_INSERT, {**params, "step": step, "data": data, "sha256": sha256})
    if result.rowcount != 1:
        return False
    # 和 INSERT 在同一个事务里：要么新的写进去、旧的删掉，要么都不发生。
    # 阈值在 Python 里算：写成 :seq - :keep，两个参数类型都未知，PG 报 "operator is not unique"
    await session.execute(_PRUNE, {"task_id": task_id, "attempt": attempt, "cutoff": seq - KEEP_PER_ATTEMPT})
    return True


async def latest_checkpoint(
    session: AsyncSession, task_id: uuid.UUID, *, before_attempt: int
) -> Checkpoint | None:
    """之前的 attempt 留下的最新一份检查点。

    只看 attempt < before_attempt：本次 attempt 刚认领还没写过，带上这个条件也不会读到自己的。
    按 attempt 再按 seq 倒序：attempt 2 一份都没写就挂了，attempt 3 会拿到 attempt 1 的最新一份。
    """
    row = (await session.execute(_LATEST, {"task_id": task_id, "before_attempt": before_attempt})).first()
    if row is None:
        return None
    return Checkpoint(attempt=row.attempt, seq=row.seq, step=row.step, data=bytes(row.data), sha256=row.sha256)
