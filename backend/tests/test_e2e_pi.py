"""Pi 端到端验收（阶段 2/3/4）：真实 GitHub 仓库 + Docker 沙箱里的真实 Pi + 真实 Houston LLM Proxy + 真实 DeepSeek。

运行（默认被 addopts 排除）：
    set -a; source ~/Projects/CodeHarness/.env; set +a
    cd backend && uv run pytest tests/test_e2e_pi.py -m e2e -s

验证完整生产链路：
  1. POST /llm-keys 加密存入 DeepSeek key → POST /tasks(executor_type="pi") 钉 SHA
  2. fail-to-pass 前置：原始代码上测试必须失败
  3. 认领 → execute_task（PiExecutor → houston-sandbox:dev → 真实 LLM Proxy → DeepSeek Anthropic 端点）
  4. 任务 SUCCEEDED，事件流含 Pi 翻译事件，代理记上了 usage_records，token 不泄露
  5. patch 改到了 app.py，不含 .houston-env/；独立干净检出 + 原版测试文件通过
  6. 第 2 轮追问（POST /tasks/{id}/turns）：从第 1 轮检查点恢复并能看到上一轮上下文
"""

import asyncio
import contextlib
import os
import secrets
import shutil
import socket
import subprocess
import uuid
from pathlib import Path

import pytest
import uvicorn
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.db.session import get_sessionmaker
from app.models.task import Task, TaskStatus
from app.models.task_event import TaskEvent
from app.models.usage_record import UsageRecord
from app.proxy.main import app as proxy_app
from app.services import claiming
from app.services.artifacts import ARTIFACT_FILES, ArtifactName, artifacts_dir, workspace_dir
from app.worker.executors.pi import PI_SESSION_FILE_PARTS, PiExecutor
from app.worker.sandbox import DockerSandbox, _DockerRun
from app.worker.task import EXECUTORS, execute_task
from tests.test_e2e_rove import (
    E2E_ROOT,
    E2E_TIMEOUT,
    FIXED_FILE,
    PROMPT,
    REPO_URL,
    TEST_COMMAND,
    TEST_FILE,
    _image_exists,
    banner,
    fresh_checkout,
    git,
    run_in_sandbox,
)
from tests.test_auth import fast_bcrypt, jwt_headers  # noqa: F401
from tests.worker_patch import patch_worker

PI_E2E_MODEL = os.environ.get("PI_E2E_MODEL", "deepseek-flash")


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not os.environ.get("LLM_API_KEY"), reason="需要 LLM_API_KEY（DeepSeek key）"),
    pytest.mark.skipif(not _image_exists(settings.sandbox_image), reason=f"缺少沙箱镜像 {settings.sandbox_image}"),
]


class _HostProxyDockerRun(_DockerRun):
    """e2e 专用：让一次性容器经 host.docker.internal 连到本进程起的真实 Houston LLM Proxy（连接测试库）。"""

    def docker_args(self, argv, env, secret_keys):
        args = super().docker_args(argv, env, secret_keys)
        if self.egress:
            idx = args.index("--network")
            # 把沙箱容器切到默认 bridge 并映射 host.docker.internal，其余安全参数（只读根、cap-drop、non-root 等）完全不变
            args[idx : idx + 2] = ["--add-host", "host.docker.internal:host-gateway"]
        return args


class _HostProxyDockerSandbox(DockerSandbox):
    def prepare(self, task_id, attempt, workspace, *, egress=False):
        task_id = uuid.UUID(str(task_id))
        workspace = Path(workspace).resolve()
        return _HostProxyDockerRun(self, task_id, attempt, workspace, egress=egress)

    async def _create_network(self, name, task_id, attempt):
        return  # 测试走本进程代理，不建容器网络

    async def _remove_network(self, name):
        return True


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("0.0.0.0", 0))
        return s.getsockname()[1]


@contextlib.asynccontextmanager
async def _running_proxy(session_factory):
    """在当前事件循环启动真实的 app.proxy.main:app（绑定测试库）。"""
    port = _free_port()
    proxy_app.dependency_overrides[get_sessionmaker] = lambda: session_factory
    config = uvicorn.Config(proxy_app, host="0.0.0.0", port=port, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started, "LLM proxy failed to start"
        yield port
    finally:
        server.should_exit = True
        await task
        proxy_app.dependency_overrides.pop(get_sessionmaker, None)


async def test_pi_fixes_real_repo_via_proxy_and_supports_follow_up(anon_client, engine, monkeypatch):
    run_root = E2E_ROOT / f"pi-{uuid.uuid4().hex[:10]}"
    run_root.mkdir(parents=True)
    ws_root = run_root / "workspaces"

    # 确保能加解密测试 key
    if settings.llm_key_secret is None:
        monkeypatch.setattr(settings, "llm_key_secret", SecretStr(secrets.token_hex(32)))

    headers = await jwt_headers(anon_client)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    patch_worker(monkeypatch, "SessionLocal", session_factory)

    async with _running_proxy(session_factory) as proxy_port:
        monkeypatch.setattr(settings, "llm_proxy_url", f"http://host.docker.internal:{proxy_port}")

        box = _HostProxyDockerSandbox(
            settings.sandbox_image,
            workspace_root=ws_root,
            prefix=f"{settings.sandbox_prefix}-e2e-pi",
            cpus=settings.sandbox_cpus,
            memory=settings.sandbox_memory,
            pids_limit=settings.sandbox_pids_limit,
            tmpfs_size=settings.sandbox_tmpfs_size,
            user=settings.sandbox_user,
        )
        executor = PiExecutor(
            settings.pi_command,
            ws_root,
            settings.rove_kill_grace,
            sandbox=box,
            artifact_max_bytes=settings.artifact_max_bytes,
            test_timeout=settings.test_timeout,
        )
        monkeypatch.setitem(EXECUTORS, PiExecutor.name, executor)

        # ① 存入 DeepSeek key 并提交 Pi 任务
        key_resp = await anon_client.post("/llm/keys", headers=headers, json={
            "name": "e2e-deepseek",
            "provider": "deepseek",
            "api_key": os.environ["LLM_API_KEY"],
            "model": PI_E2E_MODEL,
        })
        assert key_resp.status_code == 201, key_resp.text
        key_id = key_resp.json()["id"]

        resp = await anon_client.post("/tasks", headers=headers, json={
            "title": "Pi 修复商品列表第二页返回空数据",
            "prompt": PROMPT,
            "executor_type": "pi",
            "test_command": TEST_COMMAND,
            "repo_url": REPO_URL,
            "llm_key_id": key_id,
            "llm_model": PI_E2E_MODEL,
        })
        assert resp.status_code == 201, resp.text
        body = resp.json()
        sha = body["commit_sha"]
        assert len(sha) == 40
        banner("提交 Pi 任务")
        print(f"task_id={body['id']}  model={PI_E2E_MODEL}  commit_sha={sha}")

        # ② fail-to-pass 前置：原始代码上测试必须失败
        orig = run_root / "orig"
        await fresh_checkout(orig, sha)
        pre = run_in_sandbox(orig, TEST_COMMAND)
        assert pre.returncode != 0, "原始代码上测试已经通过，这个仓库证明不了任何修复"
        assert "test_later_pages" in pre.stderr

        # ③ 认领 + 执行第 1 轮
        async with session_factory() as db:
            task = await claiming.claim(db, "e2e-pi-worker", strategy="skip_locked")
        assert task is not None and str(task.id) == body["id"]
        await asyncio.wait_for(execute_task(task, "e2e-pi-worker"), E2E_TIMEOUT)

        # ④ 检查第 1 轮状态、事件流、代理用量与安全
        async with session_factory() as db:
            final = await db.get(Task, task.id)
            events = (await db.scalars(
                select(TaskEvent).where(TaskEvent.task_id == task.id).order_by(TaskEvent.id)
            )).all()
            usages = (await db.scalars(
                select(UsageRecord).where(UsageRecord.task_id == task.id)
            )).all()

        banner(f"第 1 轮事件流（{len(events)} 条）")
        for e in events:
            msg = (e.message or "").replace("\n", " ")
            print(f"[{e.type:>14}] {msg[:160]}")

        assert final.status == TaskStatus.SUCCEEDED, f"status={final.status}"
        types = {e.type for e in events}
        assert {"run_started", "tool_call", "tool_result", "assistant_text", "checkpoint", "run_finished"} <= types
        # 代理用量已记账
        assert usages, "代理没有记上 usage_records"
        total_calls = sum(u.calls for u in usages)
        total_in = sum(u.input_tokens + u.cache_read_tokens for u in usages)
        total_out = sum(u.output_tokens for u in usages)
        assert total_calls > 0 and total_in > 0 and total_out > 0
        banner("代理用量")
        print(f"calls={total_calls} input+cache_read={total_in} output={total_out}")

        # ⑤ 产物：patch 改到了 app.py，不含 .houston-env/，且真 key 未泄漏
        ws = workspace_dir(ws_root, task.id, task.attempt)
        out = artifacts_dir(ws)
        patch_path = out / ARTIFACT_FILES[ArtifactName.PATCH]
        patch = patch_path.read_text()
        banner("patch")
        print(patch)
        assert f"--- a/{FIXED_FILE}" in patch
        diff_headers = [line for line in patch.splitlines() if line.startswith("diff --git")]
        assert all(".houston-env/" not in h for h in diff_headers), diff_headers

        real_key = os.environ["LLM_API_KEY"]
        session_text = ws.joinpath(*PI_SESSION_FILE_PARTS).read_text(errors="replace")
        assert real_key not in session_text
        assert all(real_key not in (e.message or "") for e in events)

        # ⑥ 独立复核：干净检出 + patch + 原版测试文件
        verify = run_root / "verify"
        await fresh_checkout(verify, sha)
        applied = git(verify, "apply", "--binary", str(patch_path))
        assert applied.returncode == 0, applied.stderr
        if f"a/{TEST_FILE}" in patch or f"b/{TEST_FILE}" in patch:
            git(verify, "checkout", "HEAD", "--", TEST_FILE)
        post = run_in_sandbox(verify, TEST_COMMAND)
        assert post.returncode == 0, f"独立复核失败：\n{post.stderr}"
        banner("独立复核通过 ✓")

        # ⑦ 第 2 轮追问：从第 1 轮检查点恢复，能看到上一轮上下文
        turn2_resp = await anon_client.post(f"/tasks/{task.id}/turns", headers=headers, json={
            "prompt": "用一句话说明你刚才修改了哪个文件以及修复的根因是什么，不要改代码。",
        })
        assert turn2_resp.status_code == 201, turn2_resp.text
        async with session_factory() as db:
            task2 = await claiming.claim(db, "e2e-pi-worker", strategy="skip_locked")
        assert task2 is not None and task2.turn == 2
        await asyncio.wait_for(execute_task(task2, "e2e-pi-worker"), E2E_TIMEOUT)

        async with session_factory() as db:
            final2 = await db.get(Task, task.id)
            ev2 = (await db.scalars(
                select(TaskEvent).where(TaskEvent.task_id == task.id, TaskEvent.attempt == task2.attempt).order_by(TaskEvent.id)
            )).all()
        assert final2.status == TaskStatus.SUCCEEDED
        assert any(e.type == "resumed" and (e.payload or {}).get("follow_up") is True for e in ev2)
        replies = [e.payload["text"] for e in ev2 if e.type == "assistant_text" and isinstance(e.payload, dict)]
        banner("第 2 轮追问回复")
        print("\n".join(replies))
        assert any("app.py" in r for r in replies), replies


@pytest.fixture(autouse=True)
def _keep_e2e_root_tidy():
    yield
    if E2E_ROOT.exists():
        runs = sorted(E2E_ROOT.iterdir(), key=lambda p: p.stat().st_mtime)
        for old in runs[:-5]:
            shutil.rmtree(old, ignore_errors=True)
