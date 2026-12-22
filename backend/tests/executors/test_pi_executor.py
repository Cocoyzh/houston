"""PiExecutor 验收测试（阶段 2 & 3）：事件翻译、清洗脱敏、纯函数终态矩阵、检查点安全读写、崩溃恢复与多轮追问。"""

import asyncio
import hashlib
import json
import sys
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.task_checkpoint import TaskCheckpoint
from app.models.task_event import TaskEvent
from app.models.user import User
from app.services import claiming
from app.services.artifacts import ARTIFACT_FILES, ArtifactName, artifacts_dir
from app.services.checkpoints import Checkpoint
from app.services.llm_access import LlmAccess
from app.services.llm_providers import DEFAULT_MODEL_LIMITS, model_limits
from app.worker import checkpoint_files
from app.worker.artifacts import snapshot_baseline
from app.worker.executors.base import ExecutionContext
from app.worker.executors.pi import (
    CRASH_RESUME_PROMPT,
    PI_MODELS_FILE_PARTS,
    PI_SESSION_FILE_PARTS,
    WORKSPACE_RESET_NOTICE,
    PiExecutor,
    PiOutcome,
    _decide_pi,
)
from app.worker.failures import FailureKind
from app.worker.sandbox import ExitInfo
from app.worker.task import EXECUTORS, execute_task
from tests.executors.test_rove_checkpoint import Store
from tests.executors.test_rove_executor import Recorder
from tests.test_auth import fast_bcrypt  # noqa: F401
from tests.worker_patch import patch_worker

FAKE_PI = Path(__file__).with_name("fake_pi.py")
SECRET = "houllm-secret-token-1234567890"
TIMEOUT = 10


def make_pi(tmp_path: Path, mode: str, *, llm: LlmAccess | None = None, **kw):
    rec = Recorder()
    ctx = ExecutionContext(
        task_id=uuid.uuid4(),
        attempt=1,
        title="pi-test",
        prompt="修复分页 bug\n第二行 'quote' $HOME",
        emit=rec,
        llm=llm,
    )
    ex = PiExecutor(command=[sys.executable, str(FAKE_PI), mode], workspace_root=tmp_path, **kw)
    ws = tmp_path / str(ctx.task_id) / str(ctx.attempt)
    return ex, ctx, rec, ws


# ---------- 1. 事件翻译、配置写入、env 白名单与密钥脱敏 ----------


async def test_pi_event_translation_and_no_thinking_leak(tmp_path):
    ex, ctx, rec, _ = make_pi(tmp_path, "ok", llm=LlmAccess(SECRET, "deepseek-flash", None))
    store = Store()
    ctx.save_checkpoint = store.save
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)

    assert result.success, result.message
    types = rec.types()
    for expected in ("run_started", "tool_call", "tool_result", "usage", "assistant_text", "compaction", "checkpoint", "run_finished"):
        assert expected in types, f"缺少 {expected}：{types}"

    # thinking 块不得转发到 assistant_text
    assert all("secret chain of thought" not in s for s in rec.strings())
    # tool_result 用 preview 字段（对齐前端 Conversation.vue / RawEvents.vue）
    tool_res = next(p for t, _, p in rec.events if t == "tool_result")
    assert tool_res["call_id"] == "call_1"
    assert tool_res["name"] == "read"
    assert tool_res["preview"] == "print(1)\n"
    assert tool_res["duration_ms"] == 5
    # run_finished 带 final_text
    finished = next(p for t, _, p in rec.events if t == "run_finished")
    assert finished["reason"] == "completed"
    assert finished["exit_code"] == 0
    assert finished["final_text"] == "All fixed!"
    # 两次 turn_end 都存了检查点
    assert [(seq, step) for seq, step, _, _ in store.saved] == [(1, 1), (2, 2)]


async def test_pi_probe_models_json_env_and_no_token_in_files_or_argv(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret-db")
    monkeypatch.setenv("LLM_API_KEY", "worker-real-key-should-not-leak")
    llm = LlmAccess(SECRET, "deepseek-flash", None)
    ex, ctx, rec, ws = make_pi(tmp_path, "probe", llm=llm)
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success, result.message

    probe = json.loads((ws / "probe.json").read_text())
    env = set(probe["env"])
    assert "DATABASE_URL" not in env and "LLM_API_KEY" not in env
    assert probe["token_present"] is True
    assert probe["pi_offline"] == "1"
    # prompt 和 token 都不能出现在 argv 里
    argv_joined = " ".join(probe["argv"])
    assert SECRET not in argv_joined
    assert "修复分页" not in argv_joined
    assert probe["cmd"] == {"id": "p1", "type": "prompt", "message": ctx.prompt}
    # models.json 只引用环境变量名，不写明文 token
    assert SECRET not in probe["models_raw"]
    houston = probe["models_json"]["providers"]["houston"]
    assert houston["api"] == "anthropic-messages"
    assert houston["apiKey"] == "$HOUSTON_LLM_TOKEN"
    assert houston["baseUrl"] == settings.llm_proxy_url
    assert houston["models"][0]["id"] == "deepseek-flash"
    assert houston["models"][0]["contextWindow"] == 1_000_000
    assert houston["models"][0]["maxTokens"] == 131_072
    assert houston["models"][0]["reasoning"] is True
    assert houston["models"][0]["compat"] == {"forceAdaptiveThinking": True}
    assert probe["settings_json"]["enableAnalytics"] is False
    assert probe["settings_json"]["defaultThinkingLevel"] == "high"
    assert ["--thinking", "high"] == probe["argv"][-2:]
    # patch 不含 .houston-env/
    patch = (artifacts_dir(ws) / ARTIFACT_FILES[ArtifactName.PATCH]).read_text()
    diff_files = [line for line in patch.splitlines() if line.startswith("diff --git")]
    assert diff_files == ["diff --git a/probe.json b/probe.json"], diff_files


async def test_pi_untrusted_output_sanitized_and_secret_redacted(tmp_path):
    ex, ctx, rec, _ = make_pi(tmp_path, "garbage", llm=LlmAccess(SECRET, "deepseek-flash", None))
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success, result.message

    all_strings = rec.strings()
    assert all(SECRET not in s for s in all_strings), "token 泄露进事件流"
    assert all("\x00" not in s for s in all_strings), "NUL 字节未清洗"
    assert all("AFTER_SETTLED" not in s for s in all_strings), "agent_settled 之后不应再转发"
    assert "unknown_evil_event" not in rec.types()
    # 1 条非 JSON + 1 条未知事件 = 丢弃 2 行（已知忽略事件不计入）
    assert any("丢弃了 2 行" in m for t, m, _ in rec.events if t == "log"), rec.events


async def test_pi_long_assistant_text_not_double_truncated(tmp_path):
    """回归测试：超长回复只截断一次，assistant_text.text 与 run_finished.final_text 必须完全一致（前端去重才生效）。"""
    ex, ctx, rec, _ = make_pi(tmp_path, "garbage", llm=LlmAccess(SECRET, "deepseek-flash", None))
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success, result.message
    assistant_text = next(p["text"] for t, _, p in rec.events if t == "assistant_text")
    final_text = next(p["final_text"] for t, _, p in rec.events if t == "run_finished")
    assert assistant_text == final_text
    assert "[truncated 3 chars]" in assistant_text  # "x"*100_000 + "***" (token 替换后 3 字符) → 仅截断一次


async def test_pi_streams_text_deltas_without_db_rows(tmp_path):
    """message_update 的 thinking_delta / text_delta 经 stream_delta 回调推送，不落库（不进 ctx.emit）。"""
    deltas: list[tuple[str, str]] = []

    async def on_delta(kind: str, chunk: str) -> None:
        deltas.append((kind, chunk))

    ex, ctx, rec, _ = make_pi(tmp_path, "ok", llm=LlmAccess(SECRET, "deepseek-flash", None))
    ctx.stream_delta = on_delta
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success, result.message
    assert deltas == [("thinking_delta", "thinking..."), ("assistant_delta", "working...")]
    assert "assistant_delta" not in rec.types()
    assert "thinking_delta" not in rec.types()


def test_needs_python_venv_skips_pure_non_python_repo(tmp_path):
    rec = Recorder()
    ts_repo = tmp_path / "ts"
    ts_repo.mkdir()
    (ts_repo / "package.json").write_text('{"name":"demo"}')
    (ts_repo / "index.ts").write_text("export const x = 1;\n")
    ctx_ts = ExecutionContext(task_id=uuid.uuid4(), attempt=1, title="t", prompt="p", emit=rec, repo_url="https://example.com/ts.git")
    assert PiExecutor._needs_python_venv(ctx_ts, ts_repo) is False

    # 无仓库任务或 Python 测试命令或含 pyproject.toml 时都需要建 venv
    ctx_empty = ExecutionContext(task_id=uuid.uuid4(), attempt=1, title="t", prompt="p", emit=rec)
    assert PiExecutor._needs_python_venv(ctx_empty, ts_repo) is True
    ctx_py_test = ExecutionContext(task_id=uuid.uuid4(), attempt=1, title="t", prompt="p", emit=rec, repo_url="https://example.com/ts.git", test_command="pytest -q")
    assert PiExecutor._needs_python_venv(ctx_py_test, ts_repo) is True
    (ts_repo / "pyproject.toml").write_text("[project]\nname='x'\n")
    assert PiExecutor._needs_python_venv(ctx_ts, ts_repo) is True


async def test_pi_tool_error_does_not_fail_task(tmp_path):
    ex, ctx, rec, _ = make_pi(tmp_path, "tool_error")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success
    tool_res = next(p for t, _, p in rec.events if t == "tool_result")
    assert tool_res["is_error"] is True


def test_model_limits_known_and_conservative_fallback(caplog):
    assert model_limits("deepseek-flash").context_window == 1_000_000
    assert model_limits("deepseek-flash").max_tokens == 131_072
    assert model_limits("deepseek-flash").reasoning is True
    assert model_limits("deepseek-v4-pro").max_tokens == 131_072
    assert model_limits("deepseek-reasoner").max_tokens == 65_536
    assert model_limits("claude-opus-5-5").max_tokens == 64_000
    assert model_limits("deepseek-chat").reasoning is False
    with caplog.at_level("WARNING"):
        lim = model_limits("unknown-custom-model-xyz")
    assert lim == DEFAULT_MODEL_LIMITS
    assert lim.max_tokens == 65_536
    assert "unknown-custom-model-xyz" in caplog.text


# ---------- 2. 终态判定矩阵（纯函数表驱动 + fake_pi 联动） ----------


K = FailureKind


@pytest.mark.parametrize(
    ("outcome", "rc", "exit_info", "ok", "kind", "reason"),
    [
        # 正常完成
        (PiOutcome(saw_settled=True, last_stop_reason="stop"), 0, ExitInfo(0, cause="exited with code 0"), True, None, None),
        # 达到输出上限
        (PiOutcome(saw_settled=True, last_stop_reason="length"), 0, ExitInfo(0, cause="exited with code 0"), False, K.AGENT_INCOMPLETE, "max_tokens"),
        # HTTP 401 / 403 / 400 → CONFIG
        (PiOutcome(saw_settled=True, last_stop_reason="error", last_error_message='401 {"error":{"type":"authentication_error"}}'), 0, ExitInfo(0), False, K.CONFIG, "http_401"),
        (PiOutcome(saw_settled=True, last_stop_reason="error", last_error_message='403 {"error":{"type":"permission_error"}}'), 0, ExitInfo(0), False, K.CONFIG, "http_403"),
        (PiOutcome(saw_settled=True, last_stop_reason="error", last_error_message='400 {"error":{"type":"invalid_request_error","message":"Houston: field not allowed"}}'), 0, ExitInfo(0), False, K.CONFIG, "http_400"),
        # HTTP 429 / 5xx / 连接失败 / 超时 → UPSTREAM_TRANSIENT
        (PiOutcome(saw_settled=True, last_stop_reason="error", last_error_message='429 {"error":{"type":"rate_limit_error"}}'), 0, ExitInfo(0), False, K.UPSTREAM_TRANSIENT, "rate_limited"),
        (PiOutcome(saw_settled=True, last_stop_reason="error", last_error_message='502 {"error":{"type":"api_error","message":"Houston: cannot reach"}}'), 0, ExitInfo(0), False, K.UPSTREAM_TRANSIENT, "http_502"),
        (PiOutcome(saw_settled=True, last_stop_reason="error", last_error_message="Connection error.: bad port"), 0, ExitInfo(0), False, K.UPSTREAM_TRANSIENT, "upstream_transient"),
        (PiOutcome(saw_settled=True, last_stop_reason="error", last_error_message="Request timed out"), 0, ExitInfo(0), False, K.UPSTREAM_TRANSIENT, "upstream_transient"),
        # 无法归类的 error → UNKNOWN (fail closed)
        (PiOutcome(saw_settled=True, last_stop_reason="error", last_error_message="weird mystery error"), 0, ExitInfo(0), False, K.UNKNOWN, "llm_error"),
        # aborted → UNKNOWN
        (PiOutcome(saw_settled=True, aborted=True, last_stop_reason="aborted"), 0, ExitInfo(0), False, K.UNKNOWN, "aborted"),
        # RPC prompt 命令直接被拒 → CONFIG
        (PiOutcome(prompt_error="Model not found"), 0, ExitInfo(0), False, K.CONFIG, "prompt_rejected"),
        # 没看到 settled / agent_end：按 exit_info 判 docker / OOM / UNKNOWN
        (PiOutcome(), 125, ExitInfo(125, docker_error=True, cause="docker error"), False, K.SANDBOX, "docker_exit_125"),
        (PiOutcome(), 137, ExitInfo(137, signal="SIGKILL", oom_killed=True, oom_is_cause=True, cause="oom"), False, K.OOM, "oom_killed"),
        (PiOutcome(), -9, ExitInfo(-9, signal="SIGKILL", cause="killed by SIGKILL"), False, K.UNKNOWN, "no_agent_settled"),
        # settled 且 stop 但进程非 0 退出 → fail closed
        (PiOutcome(saw_settled=True, last_stop_reason="stop"), 1, ExitInfo(1, cause="exited with code 1"), False, K.UNKNOWN, "unexpected_exit_1"),
    ],
)
def test_decide_pi_matrix(outcome, rc, exit_info, ok, kind, reason):
    res = _decide_pi(outcome, rc, exit_info, secrets=[])
    assert res.success is ok
    if ok:
        assert res.failure is None
    else:
        assert res.failure is not None
        assert res.failure.kind == kind
        assert res.failure.reason == reason


@pytest.mark.parametrize(
    ("mode", "expected_kind"),
    [
        ("length", K.AGENT_INCOMPLETE),
        ("error_401", K.CONFIG),
        ("error_400", K.CONFIG),
        ("error_429", K.UPSTREAM_TRANSIENT),
        ("error_503", K.UPSTREAM_TRANSIENT),
        ("error_unknown", K.UNKNOWN),
        ("prompt_rejected", K.CONFIG),
        ("aborted", K.UNKNOWN),
        ("no_settled", K.UNKNOWN),
        ("sigkill", K.UNKNOWN),
    ],
)
async def test_pi_failure_modes_end_to_end(tmp_path, mode, expected_kind):
    ex, ctx, rec, _ = make_pi(tmp_path, mode)
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert not result.success
    assert result.failure is not None
    assert result.failure.kind == expected_kind
    assert "run_finished" in rec.types()


# ---------- 3. 检查点文件层安全校验（JSONL & symlink 防护） ----------


def test_read_jsonl_checkpoint_trims_partial_tail_and_rejects_symlink(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    secret_file = tmp_path / "host_secret.txt"
    secret_file.write_text('{"leaked": true}\n')

    # 正常文件带末尾半行：自动去掉半行，保留合法行
    p = ws.joinpath(*PI_SESSION_FILE_PARTS)
    p.parent.mkdir(parents=True)
    p.write_bytes(b'{"type":"session","id":"1"}\n{"type":"message","ok":true}\n{"truncated":')
    v = checkpoint_files.read_jsonl_checkpoint(ws, PI_SESSION_FILE_PARTS)
    assert v.data == b'{"type":"session","id":"1"}\n{"type":"message","ok":true}\n'
    assert v.sha256 == hashlib.sha256(v.data).hexdigest()

    # 软链接目标：必须拒绝
    p.unlink()
    p.symlink_to(secret_file)
    with pytest.raises(checkpoint_files.CheckpointRejected):
        checkpoint_files.read_jsonl_checkpoint(ws, PI_SESSION_FILE_PARTS)

    # write_workspace_file 遇到软链接时删掉链接本身，不碰目标文件
    checkpoint_files.write_workspace_file(ws, PI_MODELS_FILE_PARTS, b'{"ok":1}')
    mpath = ws.joinpath(*PI_MODELS_FILE_PARTS)
    mpath.unlink()
    mpath.symlink_to(secret_file)
    checkpoint_files.write_workspace_file(ws, PI_MODELS_FILE_PARTS, b'{"replaced":true}')
    assert not mpath.is_symlink()
    assert secret_file.read_text() == '{"leaked": true}\n'


# ---------- 4. 恢复：覆盖工作区会话文件 + 工作区重置提示 ----------


async def test_pi_resume_overwrites_tampered_session_and_notifies_workspace_reset(tmp_path):
    session_bytes = b'{"type":"session","version":3,"id":"s1","cwd":"/workspace"}\n{"type":"message","message":{"role":"user","content":[{"type":"text","text":"orig"}]}}\n'
    cp = Checkpoint(attempt=1, seq=2, step=2, data=session_bytes, sha256=hashlib.sha256(session_bytes).hexdigest())

    # 场景 A：前一个 attempt 的工作区存在，但里面 session.jsonl 被篡改了 → 必须用库里那份覆盖
    ex, ctx, rec, ws = make_pi(tmp_path, "probe")
    ctx.attempt = 2
    ws = tmp_path / str(ctx.task_id) / "2"
    prev = ws.with_name("1")
    prev.mkdir(parents=True)
    (prev / "work.txt").write_text("from attempt 1\n")
    await snapshot_baseline(prev)
    tampered = prev.joinpath(*PI_SESSION_FILE_PARTS)
    tampered.parent.mkdir(parents=True)
    tampered.write_text('{"tampered": true}\n' * 10)

    store = Store(cp)
    ctx.save_checkpoint, ctx.load_checkpoint = store.save, store.load
    res = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert res.success, res.message
    probe = json.loads((ws / "probe.json").read_text())
    assert probe["session_existed_lines"] == 2  # 库里的 2 行覆盖了工作区里的 10 行篡改数据
    assert probe["cmd"]["message"] == CRASH_RESUME_PROMPT
    assert (ws / "work.txt").read_text() == "from attempt 1\n"

    # 场景 B：前一个 attempt 的工作区不存在（换了机器）→ 发送 workspace reset 提示
    ex2, ctx2, _, ws2 = make_pi(tmp_path, "probe")
    ctx2.attempt = 2
    ws2 = tmp_path / str(ctx2.task_id) / "2"
    store2 = Store(cp)
    ctx2.save_checkpoint, ctx2.load_checkpoint = store2.save, store2.load
    res2 = await asyncio.wait_for(ex2.run(ctx2), TIMEOUT)
    assert res2.success, res2.message
    probe2 = json.loads((ws2 / "probe.json").read_text())
    assert WORKSPACE_RESET_NOTICE in probe2["cmd"]["message"]
    assert CRASH_RESUME_PROMPT in probe2["cmd"]["message"]


# ---------- 5. Worker 级崩溃恢复与多轮对话（真实 DB + execute_task） ----------


async def test_pi_crash_then_resume_from_checkpoint(engine, monkeypatch, tmp_path):
    sm = async_sessionmaker(engine, expire_on_commit=False)
    patch_worker(monkeypatch, "SessionLocal", sm)
    monkeypatch.setattr(settings, "cancel_poll_interval", 0.05)
    monkeypatch.setitem(
        EXECUTORS,
        PiExecutor.name,
        PiExecutor([sys.executable, str(FAKE_PI), "ckpt_slow"], tmp_path, kill_grace=1),
    )

    async with sm() as db:
        db.add(User(id=settings.dev_user_id, username="dev-pi"))
        await db.flush()
        db.add(Task(title="t-pi", prompt="修 pi bug", user_id=settings.dev_user_id, executor_type="pi"))
        await db.commit()
        first = await claiming.claim(db, "worker-a", strategy="skip_locked")
    assert first is not None and first.attempt == 1

    runner = asyncio.create_task(execute_task(first, "worker-a"))
    n = 0
    async with sm() as db:
        for _ in range(100):
            n = await db.scalar(select(func.count()).select_from(TaskCheckpoint)) or 0
            if n == 2:
                break
            await asyncio.sleep(0.1)
    assert n == 2
    runner.cancel()  # 模拟 worker 被 kill -9
    await asyncio.wait({runner})

    async with sm() as db:
        assert (await db.get(Task, first.id)).status == TaskStatus.RUNNING
        await db.execute(
            update(Task).where(Task.id == first.id).values(lease_expires_at=func.now() - timedelta(seconds=1))
        )
        await db.commit()
        assert [r.task_id for r in await claiming.reap_expired(db)] == [first.id]
        second = await claiming.claim(db, "worker-b", strategy="skip_locked")
    assert second is not None and second.attempt == 2

    await asyncio.wait_for(execute_task(second, "worker-b"), 15)

    async with sm() as db:
        assert (await db.get(Task, first.id)).status == TaskStatus.SUCCEEDED
        events = (await db.scalars(select(TaskEvent).where(TaskEvent.attempt == 2).order_by(TaskEvent.seq))).all()
    resumed = next(e.payload for e in events if e.type == "resumed")
    assert (resumed["seq"], resumed["step"], resumed["workspace_reset"], resumed["follow_up"]) == (2, 2, False, False)
    texts = [e.payload["text"] for e in events if e.type == "assistant_text"]
    assert any("step1.txt=done in attempt 1" in t and "resumed_entries=4" in t for t in texts), texts


async def test_pi_multi_turn_follow_up_preserves_context_and_workspace(client, engine, monkeypatch, tmp_path):
    sm = async_sessionmaker(engine, expire_on_commit=False)
    patch_worker(monkeypatch, "SessionLocal", sm)
    monkeypatch.setattr(settings, "cancel_poll_interval", 0.05)
    monkeypatch.setitem(
        EXECUTORS,
        PiExecutor.name,
        PiExecutor([sys.executable, str(FAKE_PI), "turns"], tmp_path, kill_grace=1),
    )

    r = await client.post("/tasks", json={"title": "pi-turns", "prompt": "第一轮需求", "executor_type": "pi"})
    assert r.status_code == 201, r.text
    task_id = uuid.UUID(r.json()["id"])

    async with sm() as db:
        t1 = await claiming.claim(db, "worker-1", strategy="skip_locked")
    assert t1 is not None and t1.turn == 1
    await asyncio.wait_for(execute_task(t1, "worker-1"), 15)

    # 追问第 2 轮
    r2 = await client.post(f"/tasks/{task_id}/turns", json={"prompt": "第二轮追问"})
    assert r2.status_code == 201, r2.text
    async with sm() as db:
        t2 = await claiming.claim(db, "worker-1", strategy="skip_locked")
    assert t2 is not None and t2.turn == 2 and t2.attempt == 2
    await asyncio.wait_for(execute_task(t2, "worker-1"), 15)

    async with sm() as db:
        final = await db.get(Task, task_id)
        events = (await db.scalars(select(TaskEvent).where(TaskEvent.task_id == task_id, TaskEvent.attempt == 2).order_by(TaskEvent.seq))).all()
    assert final.status == TaskStatus.SUCCEEDED
    resumed = next(e.payload for e in events if e.type == "resumed")
    assert resumed["follow_up"] is True and resumed["workspace_reset"] is False
    texts = [e.payload["text"] for e in events if e.type == "assistant_text"]
    assert any('users=["第一轮需求", "第二轮追问"]' in t and 'log=["第一轮需求", "第二轮追问"]' in t for t in texts), texts
