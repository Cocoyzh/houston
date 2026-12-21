"""S4-D5 发现 1：上一个 attempt 的容器成了孤儿（worker 被 kill -9，没执行 docker stop），重派时必须先停掉它再拷工作区。

D4 的 E1：worker 死了，docker CLI 跟着死，容器不受影响，接着跑、接着写 <task>/1。
attempt 2 恢复时拷的是一个还在被写的目录：拷出来的是某个时刻的切片，拷完以后孤儿继续写旧目录、继续花钱。

造孤儿（C2）：模拟"后果"而不是"原因"。worker 死掉的后果就两条——CLI 进程没了、stop 没执行。
AbandoningSandbox 把 attempt 1 的 stop 换成"只杀 CLI"，然后取消执行，容器就留下来了。

这个测试管的是"拷之前孤儿已经停了"，它不管、也管不了另一件事：worker 死后到回收之间（生产里 30～45 秒），
孤儿已经写在检查点之后的那些改动，拷的时候照样会带过来（D3 docstring 里"已知会差一点"的放大版）。
那要靠更早地发现孤儿（reconcile 循环 / 容器自己发现 worker 没了），见 D5 收尾的已知限制。

需要 docker（Colima），和 test_docker_sandbox.py 共用镜像和工作区夹具。
"""
import asyncio
import hashlib
import uuid

import pytest

from app.services.checkpoints import Checkpoint
from app.worker.executors.base import ExecutionContext
from app.worker.executors.rove import RoveExecutor
from app.worker.sandbox import DockerSandbox
from tests.executors.test_docker_sandbox import (  # noqa: F401 夹具要导入到本模块才能用
    FAKE,
    PREFIX,
    _docker_ok,
    docker,
    test_image,
    ws_root,
)
from tests.executors.test_rove_checkpoint import Store
from tests.executors.test_rove_executor import TIMEOUT, Recorder

pytestmark = pytest.mark.skipif(not _docker_ok(), reason="docker 不可用（先 colima start）")

STEP_SECONDS = 0.2
REAPER_WINDOW = 1.0  # 生产里是 30～45 秒，这里缩短：孤儿在这段时间里多跑 ~5 步
AFTER_COPY = 1.0  # attempt 2 拷完以后再等一会儿，看孤儿还在不在写旧目录


class AbandoningSandbox(DockerSandbox):
    """attempt 1 专用：Rove 那次运行的 stop 只杀 docker CLI，不执行 docker stop / rm。等价于 worker 在 Rove 运行时被 kill -9。

    Rove 之前建 venv 的那次运行（P0.5）照常收尾：worker 是在那之后才"死"的。
    """

    def prepare(self, task_id, attempt, workspace, *, egress=False):
        run = super().prepare(task_id, attempt, workspace, egress=egress)
        real_start, real_stop = run.start, run.stop
        is_rove = False

        async def start(argv, **kw):
            nonlocal is_rove
            is_rove = argv[: len(FAKE)] == FAKE
            return await real_start(argv, **kw)

        async def stop(proc, grace):
            if not is_rove:
                return await real_stop(proc, grace)
            proc.kill()
            await proc.wait()

        run.start, run.stop = start, stop
        return run


def _container_running(name: str) -> bool:
    r = docker("inspect", "-f", "{{.State.Running}}", name)
    return r.returncode == 0 and r.stdout.strip() == "true"


async def test_orphan_is_stopped_before_its_workspace_is_copied(ws_root, test_image):
    task_id = uuid.uuid4()
    old_name = f"{PREFIX}-{task_id}-1"
    try:
        # ---------- attempt 1：跑起来、存下检查点，然后 worker "死了" ----------
        store1 = Store()
        ctx1 = ExecutionContext(task_id=task_id, attempt=1, title="t", prompt="p", emit=Recorder())
        ctx1.save_checkpoint, ctx1.load_checkpoint = store1.save, store1.load
        ex1 = RoveExecutor(command=[*FAKE, "steady", "1000", str(STEP_SECONDS)], workspace_root=ws_root,
                           sandbox=AbandoningSandbox(test_image, workspace_root=ws_root, prefix=PREFIX))
        run1 = asyncio.create_task(ex1.run(ctx1))
        async with asyncio.timeout(TIMEOUT):
            while len(store1.saved) < 3:
                await asyncio.sleep(0.05)
        run1.cancel()
        await asyncio.gather(run1, return_exceptions=True)
        assert _container_running(old_name), "前提没成立：杀掉 CLI 以后容器也没了，造不出孤儿"

        seq, step, data, _ = store1.saved[-1]  # 数据库里最后一份：worker 死了，之后没人再存
        cp = Checkpoint(attempt=1, seq=seq, step=step, data=data, sha256=hashlib.sha256(data).hexdigest())
        await asyncio.sleep(REAPER_WINDOW)

        # ---------- attempt 2：被回收后重新认领，从 attempt 1 的检查点恢复 ----------
        rec2 = Recorder()
        ctx2 = ExecutionContext(task_id=task_id, attempt=2, title="t", prompt="p", emit=rec2)
        ctx2.save_checkpoint, ctx2.load_checkpoint = Store().save, Store(cp).load
        ex2 = RoveExecutor(command=[*FAKE, "probe"], workspace_root=ws_root,
                           sandbox=DockerSandbox(test_image, workspace_root=ws_root, prefix=PREFIX))
        result = await asyncio.wait_for(ex2.run(ctx2), TIMEOUT)
        assert result.success, result.message
        await asyncio.sleep(AFTER_COPY)

        ws1, ws2 = ws_root / str(task_id) / "1", ws_root / str(task_id) / "2"
        assert (ws2 / "progress.txt").exists(), "attempt 1 的工作区没有被拷过来（走了重新检出）"
        old_lines = (ws1 / "progress.txt").read_text().splitlines()
        copied = (ws2 / "progress.txt").read_text().splitlines()

        assert not _container_running(old_name), (
            f"attempt 2 都跑完了，attempt 1 的容器还在跑：{old_name}"
        )
        assert old_lines == copied, (
            f"拷完以后孤儿还在写旧工作区：拷过来 {len(copied)} 行，旧目录现在 {len(old_lines)} 行"
            f"（多出来的第一行：{old_lines[len(copied)] if len(old_lines) > len(copied) else '-'}）"
        )
    finally:
        ids = docker("ps", "-aq", "--filter", f"label={PREFIX}.task_id={task_id}").stdout.split()
        if ids:
            docker("rm", "-f", *ids)


async def test_only_older_attempts_are_removed(ws_root):
    """慢 worker（认领 attempt 2 后卡住，任务已被别人以 attempt 3 接手）走到这里，不能删掉 attempt 3 的容器。"""
    task_id = uuid.uuid4()
    names = {n: f"{PREFIX}-{task_id}-{n}" for n in (1, 3)}
    try:
        for n, name in names.items():
            r = docker("run", "-d", "--name", name, "--label", f"{PREFIX}.task_id={task_id}",
                       "--label", f"{PREFIX}.attempt={n}", "alpine", "sleep", "60")
            assert r.returncode == 0, r.stderr
        box = DockerSandbox("alpine", workspace_root=ws_root, prefix=PREFIX)

        assert await box.stop_previous_attempts(task_id, 2) is True
        assert docker("inspect", names[1]).returncode != 0, "attempt 1 的容器还在"
        assert _container_running(names[3]), "删掉了比自己新的 attempt 的容器"
        assert await box.stop_previous_attempts(task_id, 2) is True, "没有可删的也应该是 True"
    finally:
        docker("rm", "-f", *names.values())


async def test_docker_unavailable_means_unknown(ws_root):
    """docker 命令本身失败（dockerd 挂了之类）：不能当成"已经没有了"，否则会去拷一个可能还在被写的目录。"""
    box = DockerSandbox("alpine", workspace_root=ws_root, prefix=PREFIX, docker="false")  # /usr/bin/false：rc=1
    assert await box.stop_previous_attempts(uuid.uuid4(), 2) is False
