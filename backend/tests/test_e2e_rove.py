"""S2-D5 端到端：真实 GitHub 仓库 + Docker 沙箱里的真实 Rove + 真实 LLM。

运行（默认被 addopts 排除）：
    set -a; source ~/Projects/CodeHarness/.env; set +a
    cd backend && uv run pytest -m e2e -s

走的是生产路径：POST /tasks（ls-remote 钉 SHA）→ 认领 → execute_task（拉取 → 基线 → Rove → 产物）。
只断言不变量，不断言 Agent 具体怎么改：
  1. fail-to-pass 前置：原始代码上测试必须失败，否则"修复后通过"什么也证明不了
  2. 任务 SUCCEEDED，事件流里有检出记录和 Rove 的事件
  3. patch 改到了 app.py，不含 Rove 自己的状态目录；Rove 的命令没有被 headless 审批拦截
  4. 独立复核：把 patch 打到一份干净检出上，**测试文件恢复成原版**，在沙箱里跑测试必须通过
     （防止 Agent 靠改测试"修好"bug；worker 自己跑的测试用的是 Agent 改过的工作区）
工作区和产物留在 ~/houston-workspaces/_e2e/ 下，跑完可以人工查看。
"""

import asyncio
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.services import claiming
from app.services.artifacts import ARTIFACT_FILES, ArtifactName, artifacts_dir, workspace_dir
from app.worker import repo
from app.worker.executors.rove import RoveExecutor
from app.worker.sandbox import DockerSandbox
from app.worker.task import EXECUTORS, execute_task
from tests.worker_patch import patch_worker

REPO_URL = "https://github.com/Cocoyzh/agent-sandbox-pagination"
TEST_COMMAND = "python3 -m unittest -v"
TEST_FILE = "test_app.py"
FIXED_FILE = "app.py"
E2E_TIMEOUT = 900.0  # Rove 本身没有总时限（S3 的预算再加），这里兜底
# Colima 只把 ~/houston-workspaces 共享给 VM，pytest 的 tmp_path 挂不进容器
E2E_ROOT = Path.home() / "houston-workspaces" / "_e2e"

PROMPT = """修复 GitHub issue #1：修复商品列表第二页返回空数据的问题

`GET /api/items` 提供按 ID 升序排列的 5 条商品。请求 `GET /api/items?page=2&page_size=2` 时，\
接口返回 HTTP 200，`total` 为 `5`，但 `items` 是空数组。第二页应该返回 ID 为 `3` 和 `4` 的商品。

在任务仓库根目录运行 `python3 -m unittest -v` 即可复现。测试使用 Python 标准库，无需启动服务或安装依赖。

## 验收标准

- `page_size=2` 时，第 1、2、3、4 页依次返回商品 ID `[1, 2]`、`[3, 4]`、`[5]`、`[]`。
- `page_size=3` 时，第 2 页返回 `[4, 5]`。`total` 始终表示商品总数，响应字段和默认分页行为保持一致。
- 非法分页参数继续返回 HTTP 400。已有测试全部通过。

请在当前任务工作区完成修复，并报告根因、测试命令和结果。
"""


def _image_exists(image: str) -> bool:
    try:
        r = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
    except FileNotFoundError:
        return False
    return r.returncode == 0


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not os.environ.get("LLM_API_KEY"), reason="需要 LLM_API_KEY（source Rove 的 .env）"),
    pytest.mark.skipif(not _image_exists(settings.sandbox_image), reason=f"缺少沙箱镜像 {settings.sandbox_image}"),
]


def run_in_sandbox(workdir: Path, command: str) -> subprocess.CompletedProcess:
    """在一次性容器里跑测试：断网、只读根、无特权。跑的是 Agent 改过的代码，不能在宿主机上执行。"""
    return subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
         "--security-opt", "no-new-privileges", "--tmpfs", "/tmp:rw,size=16m",
         "--user", settings.sandbox_user, "--env", "HOME=/tmp",
         "--mount", f"type=bind,src={workdir},dst=/workspace", "--workdir", "/workspace",
         settings.sandbox_image, "sh", "-c", command],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip


async def fresh_checkout(dest: Path, sha: str) -> None:
    dest.mkdir(parents=True)
    await repo.checkout(dest, REPO_URL, sha)


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def banner(title: str) -> None:
    print(f"\n{'─' * 20} {title} {'─' * 20}")


async def test_rove_fixes_real_repo(client, engine, monkeypatch):
    run_root = E2E_ROOT / uuid.uuid4().hex[:12]
    run_root.mkdir(parents=True)
    ws_root = run_root / "workspaces"

    # worker 用测试库，Rove 执行器的工作区放在本次运行的目录下
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    patch_worker(monkeypatch, "SessionLocal", session_factory)
    box = DockerSandbox(
        settings.sandbox_image, workspace_root=ws_root, prefix=f"{settings.sandbox_prefix}-e2e",
        cpus=settings.sandbox_cpus, memory=settings.sandbox_memory, pids_limit=settings.sandbox_pids_limit,
        tmpfs_size=settings.sandbox_tmpfs_size, user=settings.sandbox_user,
    )  # fmt: skip
    executor = RoveExecutor(
        settings.rove_command, ws_root, settings.rove_kill_grace, sandbox=box,
        artifact_max_bytes=settings.artifact_max_bytes, test_timeout=settings.test_timeout,
    )  # fmt: skip
    monkeypatch.setitem(EXECUTORS, RoveExecutor.name, executor)

    # ① 提交：服务端 ls-remote 把默认分支钉成 commit_sha
    resp = await client.post("/tasks", json={
        "title": "修复商品列表第二页返回空数据",
        "prompt": PROMPT,
        "executor_type": "rove",
        "test_command": TEST_COMMAND,
        "repo_url": REPO_URL,
    })  # fmt: skip
    assert resp.status_code == 201, resp.text
    body = resp.json()
    sha = body["commit_sha"]
    assert len(sha) == 40
    banner("提交")
    print(f"task_id={body['id']}  commit_sha={sha}")

    # ② fail-to-pass 前置：原始代码上测试必须失败
    orig = run_root / "orig"
    await fresh_checkout(orig, sha)
    pre = run_in_sandbox(orig, TEST_COMMAND)
    assert pre.returncode != 0, "原始代码上测试已经通过，这个仓库证明不了任何修复"
    assert "test_later_pages" in pre.stderr
    banner("前置检查")
    print("原始代码：测试失败 ✓（test_later_pages）")

    # ③ 认领 + 执行：和 run_worker 走同一条路径
    async with session_factory() as db:
        task = await claiming.claim(db, "e2e-worker", strategy="skip_locked")
    assert task is not None and str(task.id) == body["id"]
    await asyncio.wait_for(execute_task(task, "e2e-worker"), E2E_TIMEOUT)

    # ④ 结果：状态 + 事件流
    async with session_factory() as db:
        final = await db.get(Task, task.id)
        events = (await db.scalars(
            select(TaskEvent).where(TaskEvent.task_id == task.id).order_by(TaskEvent.id)
        )).all()  # fmt: skip
    banner(f"事件流（{len(events)} 条）")
    for e in events:
        msg = (e.message or "").replace("\n", " ")
        print(f"[{e.type:>10}] {msg[:160]}")
    assert final.status == TaskStatus.SUCCEEDED, f"status={final.status} events 见上"
    types = {e.type for e in events}
    assert any((e.message or "").startswith(f"[repo] 检出 {sha[:12]}") for e in events)
    assert types - {"start", "log"}, f"没有 Rove 自己的事件：{types}"

    # ⑤ 产物：patch 改到了 app.py
    ws = workspace_dir(ws_root, task.id, task.attempt)
    out = artifacts_dir(ws)
    patch_path = out / ARTIFACT_FILES[ArtifactName.PATCH]
    patch = patch_path.read_text()
    banner("patch")
    print(patch)
    assert f"--- a/{FIXED_FILE}" in patch
    for state_dir in (".rove/", ".tasks/", ".team/"):
        assert f"b/{state_dir}" not in patch, f"Rove 的状态目录 {state_dir} 进了 patch"
    # Rove 的审批被拒会打到 stderr：出现就说明 Agent 没能真正执行命令（比如跑不了测试），只是在"蒙"
    stderr_log = (ws.parent / f"{task.attempt}.stderr.log").read_text(errors="replace")
    assert "headless 拒绝" not in stderr_log, "Rove 的命令被审批拦截：\n" + stderr_log[-1500:]
    # 工具调用失败不一定是问题（Agent 会换个办法），但要让人看见：权限误拦、镜像缺工具都是从这里发现的
    failed = [e.payload for e in events if e.type == "tool_result" and (e.payload or {}).get("is_error")]
    banner(f"失败的工具调用（{len(failed)} 次）")
    for p in failed:
        print(f"{p.get('name')} [{p.get('error_kind')}] {str(p.get('preview'))[:150]}")
    touched_tests = f"a/{TEST_FILE}" in patch or f"b/{TEST_FILE}" in patch
    test_output = (out / ARTIFACT_FILES[ArtifactName.TEST_OUTPUT]).read_text()
    banner("worker 跑的测试（Agent 改过的工作区）")
    print(test_output[-1500:])

    # ⑥ 独立复核：干净检出 + patch + 原版测试文件
    verify = run_root / "verify"
    await fresh_checkout(verify, sha)
    applied = git(verify, "apply", "--binary", str(patch_path))
    assert applied.returncode == 0, applied.stderr
    if touched_tests:
        git(verify, "checkout", "HEAD", "--", TEST_FILE)
    post = run_in_sandbox(verify, TEST_COMMAND)
    banner("独立复核（原版测试）")
    print(f"Agent 改过测试文件：{'是（已恢复原版）' if touched_tests else '否'}")
    print(post.stderr[-800:])
    assert post.returncode == 0, "patch 打到干净代码上、用原版测试，没有通过"
    print(f"\n工作区与产物：{run_root}")


@pytest.fixture(autouse=True)
def _keep_e2e_root_tidy():
    """只保留最近 5 次运行，便于人工查看又不会无限堆积。"""
    yield
    if E2E_ROOT.exists():
        runs = sorted(E2E_ROOT.iterdir(), key=lambda p: p.stat().st_mtime)
        for old in runs[:-5]:
            shutil.rmtree(old, ignore_errors=True)
