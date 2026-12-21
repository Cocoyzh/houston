"""S2-D6 失败矩阵：每种失败最后落到哪个 FailureKind、能不能重试。

断言全部写在结构化字段（kind / retryable / reason / facts）上，不靠 message 文本：
message 是给人看的，改个措辞不该让测试失败，也不该让分类逻辑失效。

分三层测：
1. 纯函数（不起进程、不碰 docker）：RETRYABLE 表、异常分类、沙箱的 exit_info、Rove 的 _decide；
2. 本地假 Rove 端到端（LocalSandbox）：第 1–5、10、12 行，验证翻译层真的接上了；
3. 容器里的行（OOM、docker 125）在 test_docker_sandbox.py，需要 Colima。

| # | 场景 | failure_kind | retryable |
|---|---|---|---|
| 1 | completed，exit 0 | —（succeeded） | — |
| 2 | exit 3（rate_limited / llm_timeout / llm_unavailable） | upstream_transient | ✅ |
| 3 | exit 4（auth_failed / bad_request / config_error） | config | ❌ |
| 4 | exit 5（max_steps / refusal / …） | agent_incomplete | ❌ |
| 5 | exit 1（crashed） | agent_crash | ❌ |
| 6 | Rove 本身被 OOM（137 + OOMKilled，不是我们停的） | oom | ❌ |
| 7 | 工具被 OOM，Rove 照常完成 | —（succeeded + log 事件） | — |
| 8 | 工具被 OOM，之后死于别的原因 | 按真实死因；oom_killed 只进 facts | — |
| 9 | docker 125/126/127 | sandbox | ❌ |
| 10 | 没有 run_finished / 声明与退出码不符 | unknown（fail closed） | ❌ |
| 11 | 仓库检出失败（入口②） | repo_rejected / upstream_transient | ❌ / ✅ |
| 12 | 工具失败（tool_result.is_error） | —（不改变状态） | — |
| 13 | 测试没过但 Rove 说完成：顺延，决定是 failed + tests_failed | | |
"""
import asyncio
import sys
import uuid
from pathlib import Path

import pytest

from app.worker.executors.rove import _decide
from app.worker.failures import (
    RETRYABLE,
    Failure,
    FailureKind,
    classify_exception,
    unspecified,
)
from app.worker.repo import CheckoutError, CheckoutRejected, CheckoutUnavailable
from app.worker.sandbox import DockerSandbox, ExitInfo, LocalSandbox
from tests.executors.test_rove_executor import FAKE_ROVE, TIMEOUT, make

K = FailureKind


# ---------- 1. RETRYABLE 表与 payload ----------

def test_every_kind_has_a_retry_decision():
    """新增一个 kind 却忘了填表，Failure.retryable 会 KeyError——在这里先炸。"""
    assert set(RETRYABLE) == set(FailureKind)


def test_only_transient_is_retryable():
    assert [k for k, r in RETRYABLE.items() if r] == [K.UPSTREAM_TRANSIENT]


def test_payload_shape():
    f = Failure(K.UPSTREAM_TRANSIENT, "rate_limited", {"exit_code": 3})
    assert f.to_payload() == {
        "failure_kind": "upstream_transient",
        "retryable": True,
        "reason": "rate_limited",
        "facts": {"exit_code": 3},
    }


def test_unspecified_fails_closed():
    assert unspecified().kind == K.UNKNOWN and not unspecified().retryable


# ---------- 2. 入口②：异常 → 类别（第 11 行） ----------

@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (CheckoutRejected("abc is a tree, not a commit"), K.REPO_REJECTED),
        (CheckoutUnavailable("git fetch timed out"), K.UPSTREAM_TRANSIENT),
        (CheckoutError("workspace is not empty"), K.UNKNOWN),  # worker 本机问题，不是仓库的错
        (KeyError("oops"), K.UNKNOWN),                          # 我们自己的 bug
        (OSError("No space left on device"), K.UNKNOWN),
    ],
)
def test_classify_exception(exc, kind):
    f = classify_exception(exc)
    assert f.kind == kind
    assert f.reason == type(exc).__name__


# ---------- 3. 沙箱的 exit_info：OOMKilled 粘性标记什么时候才是死因 ----------

def docker_run(oom_killed: bool, stopped_by_us: bool = False):
    root = Path("/nonexistent-root")
    box = DockerSandbox("img", workspace_root=root)
    task_id = uuid.uuid4()
    run = box.prepare(task_id, 1, root / str(task_id) / "1")  # prepare 只校验路径，不碰文件系统
    run.oom_killed = oom_killed
    run.stopped_by_us = stopped_by_us
    return run


@pytest.mark.parametrize(
    ("rc", "oom", "stopped", "oom_is_cause", "signal"),
    [
        (137, True, False, True, "SIGKILL"),    # 第 6 行：Rove 本身被 OOM
        (137, True, True, False, "SIGKILL"),    # 我们 SIGKILL 的，OOM 只是之前的事
        (143, True, False, False, "SIGTERM"),   # 第 8 行（bug）：OOM killer 不发 SIGTERM
        (0, True, False, False, None),          # 第 7 行：工具 OOM，Rove 正常退出
        (5, True, False, False, None),          # 第 8 行：工具 OOM，Rove 报 max_steps
        (137, False, False, False, "SIGKILL"),  # 普通 SIGKILL，与 OOM 无关
    ],
)
def test_docker_exit_info_oom_is_cause(rc, oom, stopped, oom_is_cause, signal):
    info = docker_run(oom, stopped).exit_info(rc)
    assert info.oom_killed is oom, "粘性标记原样保留在 facts 里"
    assert info.oom_is_cause is oom_is_cause
    assert info.signal == signal


@pytest.mark.parametrize("rc", [125, 126, 127])
def test_docker_exit_info_docker_error(rc):
    assert docker_run(False).exit_info(rc).docker_error
    assert not docker_run(False, stopped_by_us=True).exit_info(rc).docker_error, \
        "我们 stop 的容器，125–127 不是 docker 自己的错误"


def test_local_exit_info_never_claims_oom():
    info = LocalSandbox().prepare(uuid.uuid4(), 1, Path("/x")).exit_info(-9)
    assert info.signal == "SIGKILL" and not info.oom_killed and not info.oom_is_cause


# ---------- 4. Rove 翻译层 _decide（纯函数） ----------

def finished(reason: str, code: int) -> dict:
    return {"type": "run_finished", "reason": reason, "exit_code": code, "detail": ""}


OOM_137 = ExitInfo(137, signal="SIGKILL", oom_killed=True, oom_is_cause=True)
TOOL_OOM_143 = ExitInfo(143, signal="SIGTERM", oom_killed=True)


@pytest.mark.parametrize(
    ("row", "fin", "info", "kind", "reason"),
    [
        (2, finished("rate_limited", 3), ExitInfo(3), K.UPSTREAM_TRANSIENT, "rate_limited"),
        (2, finished("llm_timeout", 3), ExitInfo(3), K.UPSTREAM_TRANSIENT, "llm_timeout"),
        (3, finished("auth_failed", 4), ExitInfo(4), K.CONFIG, "auth_failed"),
        (4, finished("max_steps", 5), ExitInfo(5), K.AGENT_INCOMPLETE, "max_steps"),
        (4, finished("refusal", 5), ExitInfo(5), K.AGENT_INCOMPLETE, "refusal"),
        (5, finished("crashed", 1), ExitInfo(1), K.AGENT_CRASH, "crashed"),
        (6, None, OOM_137, K.OOM, "oom_killed"),
        (6, finished("completed", 0), OOM_137, K.OOM, "oom_killed"),   # 写完 run_finished 才被 OOM
        (8, None, TOOL_OOM_143, K.UNKNOWN, "no_run_finished"),
        (8, finished("max_steps", 5), ExitInfo(5, oom_killed=True), K.AGENT_INCOMPLETE, "max_steps"),
        (9, None, ExitInfo(125, docker_error=True), K.SANDBOX, "docker_exit_125"),
        (10, None, ExitInfo(-9, signal="SIGKILL"), K.UNKNOWN, "no_run_finished"),
        (10, finished("completed", 0), ExitInfo(-15, signal="SIGTERM"), K.UNKNOWN, "run_finished_mismatch"),
        (10, finished("cancelled", 143), ExitInfo(143, signal="SIGTERM"), K.UNKNOWN, "cancelled"),  # 外部 SIGTERM
        (10, finished("weird", 42), ExitInfo(42), K.UNKNOWN, "weird"),  # 约定外的退出码
    ],
)
def test_decide_matrix(row, fin, info, kind, reason):
    result = _decide(fin, info.returncode, info, secrets=[])
    assert not result.success
    assert result.failure is not None
    assert (result.failure.kind, result.failure.reason) == (kind, reason), f"第 {row} 行"
    assert result.failure.facts["exit_code"] == info.returncode
    assert result.failure.facts["oom_killed"] is info.oom_killed, "OOM 证据要留在 facts 里"


def test_decide_success_has_no_failure():
    """第 1、7 行：成功就是成功，哪怕期间有工具被 OOM。"""
    for info in (ExitInfo(0), ExitInfo(0, oom_killed=True)):
        result = _decide(finished("completed", 0), 0, info, secrets=[])
        assert result.success and result.failure is None


def test_mismatch_keeps_claim_as_evidence_without_secrets():
    fin = finished("completed sk-test-SECRET-123456", 0)
    result = _decide(fin, -15, ExitInfo(-15, signal="SIGTERM"), secrets=["sk-test-SECRET-123456"])
    assert result.failure.facts["claimed"] == "completed ***/0"


# ---------- 5. 端到端：本地假 Rove（翻译层真的接上了） ----------

def make_exit(tmp_path: Path, reason: str, code: int):
    ex, ctx, rec, ws = make(tmp_path, "exit")
    ex.command = [sys.executable, str(FAKE_ROVE), "exit", reason, str(code)]
    return ex, ctx, rec


@pytest.mark.parametrize(
    ("reason", "code", "kind", "retryable"),
    [
        ("rate_limited", 3, K.UPSTREAM_TRANSIENT, True),
        ("auth_failed", 4, K.CONFIG, False),
        ("max_steps", 5, K.AGENT_INCOMPLETE, False),
        ("crashed", 1, K.AGENT_CRASH, False),
    ],
)
async def test_rove_exit_codes_end_to_end(tmp_path, reason, code, kind, retryable):
    ex, ctx, _ = make_exit(tmp_path, reason, code)
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert not result.success
    assert result.failure.kind == kind
    assert result.failure.retryable is retryable
    assert result.failure.reason == reason
    assert result.failure.facts["exit_code"] == code


async def test_completed_end_to_end(tmp_path):
    ex, ctx, _, _ = make(tmp_path, "ok")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success and result.failure is None


@pytest.mark.parametrize("mode", ["sigkill", "finished_then_sigterm"])
async def test_untrusted_exit_end_to_end_is_unknown(tmp_path, mode):
    ex, ctx, _, _ = make(tmp_path, mode)
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert not result.success
    assert result.failure.kind == K.UNKNOWN and not result.failure.retryable


async def test_tool_error_does_not_fail_task(tmp_path):
    """第 12 行：工具失败只是一条 tool_result，任务照常 succeeded。"""
    ex, ctx, rec, _ = make(tmp_path, "tool_error")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success and result.failure is None
    errors = [p for t, _, p in rec.events if t == "tool_result" and p.get("is_error")]
    assert len(errors) == 1, "工具失败仍要作为事件转发，让人看得到"
