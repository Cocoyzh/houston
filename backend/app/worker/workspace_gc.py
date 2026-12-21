"""工作区清理（P0.5）：删掉任务已经不需要的磁盘目录。

每轮扫一遍 workspace_root 下以任务 ID 命名的目录，到数据库里查这些任务：
  - 查不到（任务被删了）→ 整个任务目录删掉，产物也不留
  - 已归档 → 删掉工作区和基线，产物（<n>.artifacts）和 stderr 日志留着，归档的任务还能看 diff
  - 其余不动。还在用的任务，旧 attempt 的工作区由下一个 attempt 开始时自己清（checkpoint_files.prune_workspaces）

为什么由 worker 做、而不是 api 在归档 / 删除时顺手删：api 只读挂载 workspace_root（compose.yml），
而且磁盘目录在 worker 那台机器上。按数据库里的状态判断，不按目录的修改时间：
一个两周没动过的会话，用户随时可能回来追问，它的工作区不能因为"旧"就被删。

归档的那一步要拿任务的行锁再删：用户可能刚取消归档并追问，worker 正要从这个工作区拷。
取消归档和追问都会锁同一行，所以"确认还是归档状态 → 删"这一段和它们不会交错。
"""

import asyncio
import logging
import shutil
import uuid
from pathlib import Path

from sqlalchemy import select

from app.db.session import SessionLocal
from app.models.task import Task
from app.worker.checkpoint_files import prune_workspaces

logger = logging.getLogger("app.worker.workspace_gc")

_ALL = 1 << 62  # prune_workspaces 的 current / turn 取一个比任何 attempt、轮次都大的数：全部算旧的


def _task_dirs(root: Path) -> dict[uuid.UUID, Path]:
    """只认名字是 UUID 的真目录：测试和 e2e 用的 _pytest / _e2e 之类不会被碰到，软链接不跟。"""
    found = {}
    if not root.is_dir():
        return found
    for entry in root.iterdir():
        try:
            task_id = uuid.UUID(entry.name)
        except ValueError:
            continue
        if str(task_id) == entry.name and entry.is_dir() and not entry.is_symlink():
            found[task_id] = entry
    return found


async def sweep_workspaces(root: Path) -> list[str]:
    """清理一轮，返回做了什么（给日志和测试看）。"""
    dirs = await asyncio.to_thread(_task_dirs, root)
    if not dirs:
        return []
    async with SessionLocal() as db:
        rows = dict((await db.execute(
            select(Task.id, Task.archived_at).where(Task.id.in_(list(dirs)))
        )).all())
    if not rows and len(dirs) >= 5:
        # 一个都查不到：更可能是 worker 连错了库（比如指向一个空的新库），而不是用户把任务全删了。
        # 这时照删会清空所有工作区，宁可不删，留一条警告
        logger.warning("workspace_root 下的 %d 个任务目录在数据库里一个都查不到，疑似连错了库：本轮不清理", len(dirs))
        return []

    done = []
    for task_id, path in dirs.items():
        if task_id not in rows:
            await asyncio.to_thread(shutil.rmtree, path, ignore_errors=True)
            done.append(f"deleted {task_id}")
        elif rows[task_id] is not None:
            removed = await _prune_archived(task_id, path)
            if removed:
                done.append(f"archived {task_id}: {', '.join(removed)}")
    return done


async def _prune_archived(task_id: uuid.UUID, path: Path) -> list[str]:
    async with SessionLocal() as db:
        still_archived = await db.scalar(
            select(Task.id).where(Task.id == task_id, Task.archived_at.is_not(None)).with_for_update()
        )
        removed = []
        if still_archived is not None:
            # 拿着行锁删：取消归档要等这里提交。删得慢（大仓库 + venv）时取消归档会等一会儿，读请求不受影响
            removed = await asyncio.to_thread(prune_workspaces, path, current=_ALL, keep=None, turn=_ALL)
        await db.commit()
    return removed
