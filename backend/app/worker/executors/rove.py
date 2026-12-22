"""Rove 执行器：把一次 `rove run` 子进程包装成 SandboxedAgentExecutor。

工作区、恢复拷贝、venv、沙箱启停、产物与测试由 SandboxedAgentExecutor 负责；
本文件只保留 Rove 协议相关的部分：
  - 命令行（--resume .rove/resume.json）与环境变量白名单
  - prompt 走 stdin 后立即关闭（恢复模式不写直接关）
  - JSONL 事件白名单、检查点校验入库、用量入库
  - run_finished（声明）与 returncode（事实）交叉核对得出终态
"""

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.services.llm_access import LlmAccess
from app.worker import checkpoint_files
from app.worker.executors.base import ExecutionContext, ExecutionResult
from app.worker.executors.sandboxed import (
    AgentOutcome,
    ResumeState,
    SandboxedAgentExecutor,
    ToolSpans,
    classify_abnormal_exit,
    sanitize,
    summarize_event,
)
from app.worker.failures import Failure, FailureKind
from app.worker.sandbox import ExitInfo

# 只转发 Rove 协议里已知的事件；未知类型不原样落库
ALLOWED_EVENT_TYPES = frozenset(
    {"run_started", "assistant_text", "tool_call", "tool_result", "usage", "compaction", "run_finished",
     "checkpoint", "resumed",  # S4-D3
     "llm_call"}  # S5-D5
)

# 从 worker 环境透传给 Rove 的变量（Rove 实际读取的那些，见 rove 源码中的 os.getenv）
# 不透传 ROVE_TEAMMATES（headless 不支持）和 ROVE_WORKSPACE（工作区只由 cwd 决定，避免两处不一致）
ENV_PASSTHROUGH = (
    "LLM_API_KEY",
    "LLM_MODEL_ID",
    "LLM_FAST_MODEL_ID",
    "LLM_BASE_URL",
    "LLM_CONTEXT_WINDOW",
    "LLM_TIMEOUT",
    "ROVE_SEARCH_PROVIDER",
    "TAVILY_API_KEY",
)
# 它们的值出现在输出里时替换掉；docker 沙箱下只以变量名出现在 argv 里
SECRET_ENV_KEYS = ("LLM_API_KEY", "TAVILY_API_KEY")

# 翻译层（S2-D6）：Rove 的退出码约定 → 平台的失败类别。Rove 的方言只在这里出现，
# 下游（worker 的 task.py/terminal.py、S4 重试）只认 FailureKind。约定见 rove 源码 headless.py 的 EXIT_CODES。
# 已知不准：Rove 把 408/409 归进 bad_request（退出码 4），其实是临时错误——Rove 待修，这里照单全收
ROVE_EXIT_KINDS: dict[int, FailureKind] = {
    1: FailureKind.AGENT_CRASH,         # crashed
    3: FailureKind.UPSTREAM_TRANSIENT,  # llm_timeout / rate_limited / llm_unavailable
    4: FailureKind.CONFIG,              # auth_failed / bad_request / config_error
    5: FailureKind.AGENT_INCOMPLETE,    # max_steps / max_tokens / refusal / context_overflow / unexpected_stop
}
# 143 cancelled 不在表里：走到 _decide 的取消只可能来自外部 SIGTERM（我们发起的取消在 run() 里就抛出了），按 unknown


@dataclass
class _RoveOutcome(AgentOutcome):
    finished: dict[str, Any] | None = None


class RoveExecutor(SandboxedAgentExecutor):
    name = "rove"
    secret_env_keys = SECRET_ENV_KEYS

    def build_command(self, ctx: ExecutionContext, resume: ResumeState | None) -> list[str]:
        command = list(self.command)
        if resume is not None:
            command += ["--resume", checkpoint_files.RESUME_ARG]
        return command

    @staticmethod
    def build_env(llm: LlmAccess | None = None) -> dict[str, str]:
        """白名单：只给 Rove 它需要的；worker 的 DATABASE_URL 等一概不继承。PATH/HOME 由沙箱决定。"""
        env = {
            "LANG": "C.UTF-8",
            "PYTHONUTF8": "1",
        }
        for key in ENV_PASSTHROUGH:
            if key in os.environ:
                env[key] = os.environ[key]
        if llm is not None:
            # 先去掉 worker 环境里所有 LLM 配置，再填代理的：漏掉一个没覆盖的，真 key 就进沙箱了
            env = {k: v for k, v in env.items() if not k.startswith("LLM_")}
            env |= {"LLM_BASE_URL": settings.llm_proxy_url, "LLM_API_KEY": llm.token, "LLM_MODEL_ID": llm.model}
            if llm.fast_model:
                env["LLM_FAST_MODEL_ID"] = llm.fast_model
        return env

    _build_env = build_env

    async def write_resume_state(self, ctx: ExecutionContext, workspace: Path, resume: ResumeState) -> None:
        """Rove 的 --resume 契约：{"checkpoint": <检查点文件原文>, "from_attempt", "workspace_reset"}，
        多轮对话时再加 "follow_up"（P0.5，Rove 见到它就追加一条用户消息、开始新的一轮）。"""
        doc = {
            "checkpoint": json.loads(resume.checkpoint.data),  # 存库前已校验过是合法 JSON
            "from_attempt": resume.checkpoint.attempt,
            "workspace_reset": not resume.workspace_reused,
        }
        if resume.follow_up is not None:
            doc["follow_up"] = resume.follow_up
        content = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        await asyncio.to_thread(checkpoint_files.write_resume_file, workspace, content)

    async def send_input(
        self, proc: asyncio.subprocess.Process, ctx: ExecutionContext, resume: ResumeState | None
    ) -> None:
        """prompt 走 stdin 而不是 argv：argv 在 ps 里人人可见，且受 ARG_MAX 限制。"""
        assert proc.stdin is not None
        if resume is not None:
            # 恢复模式下 Rove 不读 stdin（prompt 已经在检查点的消息历史里）。照样写的话，
            # prompt 比 pipe 缓冲大时 drain 会一直等一个永远不来的读者
            proc.stdin.close()
            return
        try:
            proc.stdin.write(self._fresh_prompt(ctx).encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass  # Rove 没读 stdin 就退出了（如参数错误），结果交给 returncode 判断
        finally:
            proc.stdin.close()  # 关闭才会产生 EOF，Rove 的 sys.stdin.read() 才会返回

    async def pump_events(
        self, proc: asyncio.subprocess.Process, ctx: ExecutionContext, secrets: list[str], workspace: Path
    ) -> _RoveOutcome:
        """逐行读到 EOF。run_finished 之后仍继续读到 EOF（不读的话 Rove 再写可能卡在满的 pipe 上），只是不再转发。"""
        tools = ToolSpans(agent_name=self.name)
        try:
            return await self._pump_loop(proc, ctx, secrets, workspace, tools)
        finally:
            # 读到 EOF、Rove 被杀、本协程被取消都走这里：还没等到 tool_result 的工具 span 一律结束掉，
            # 不结束的 span 永远不会被导出，Jaeger 里就看不到"死在哪个工具上"
            tools.close()

    async def _pump_loop(
        self,
        proc: asyncio.subprocess.Process,
        ctx: ExecutionContext,
        secrets: list[str],
        workspace: Path,
        tools: ToolSpans,
    ) -> _RoveOutcome:
        assert proc.stdout is not None
        finished: dict[str, Any] | None = None
        dropped = 0
        while True:
            try:
                line = await proc.stdout.readline()
            except ValueError:
                # 单行超过 LINE_LIMIT：StreamReader 已丢掉这段数据，流可以继续读。
                # 若当时还没读到换行，该行剩下的尾巴会作为下一行出现，按非 JSON 丢弃
                # （见 CPython asyncio.streams.StreamReader.readline 的 LimitOverrunError 分支）
                dropped += 1
                continue
            if not line:
                return _RoveOutcome(dropped=dropped, finished=finished)
            if finished is not None:
                continue

            try:
                event = json.loads(line)
            except ValueError:  # 含 JSONDecodeError 与非法 UTF-8
                dropped += 1
                continue
            event_type = event.get("type") if isinstance(event, dict) else None
            if event_type not in ALLOWED_EVENT_TYPES:
                dropped += 1
                continue

            payload = sanitize(event, secrets)
            tools.on_event(payload)
            if event_type == "run_finished":
                finished = payload
            elif event_type == "checkpoint":
                # 用原始 event 里的 seq/step/sha256（清洗只动字符串，但没必要让校验依赖它）
                reason = await self._ingest_checkpoint(ctx, workspace, event)
                payload["stored"] = reason is None
                if reason is not None:
                    payload["not_stored_reason"] = sanitize(reason, secrets)
            elif event_type == "llm_call":
                # 先记用量再 emit：任务已经不归我时 emit 会抛 FencedOut 停掉执行，但这次调用的钱已经花了
                reason = await self._ingest_usage(ctx, payload)
                payload["recorded"] = reason is None
                if reason is not None:
                    payload["not_recorded_reason"] = sanitize(reason, secrets)
            await ctx.emit(event_type, summarize_event(payload), payload)

    async def _ingest_checkpoint(self, ctx: ExecutionContext, workspace: Path, event: dict[str, Any]) -> str | None:
        """Rove 说写好了一份检查点：从工作区安全地读出来、校验、带 fencing 存库。返回没存的原因，存了返回 None。

        任何失败都不影响任务：检查点只在重派时有用，少存一份最多是恢复时退回到更早的一份。
        """
        if ctx.save_checkpoint is None:
            return "未启用"
        try:
            verified = await asyncio.to_thread(
                checkpoint_files.read_checkpoint, workspace,
                seq=event.get("seq"), step=event.get("step"), sha256=event.get("sha256"),
            )
        except checkpoint_files.CheckpointRejected as e:
            return str(e)
        try:
            stored = await ctx.save_checkpoint(event["seq"], event["step"], verified.data, verified.sha256)
        except Exception as e:  # 数据库出错：记下来，不中断执行。取消（CancelledError）照常往外传
            return f"写库失败：{type(e).__name__}"
        # fencing 拒绝说明租约已经不是我的了，心跳会发现并停掉执行，这里不用再做什么
        return None if stored else "未写入（attempt 已不是当前持有者，或重复的 seq）"

    def decide(
        self,
        outcome: AgentOutcome,
        returncode: int,
        exit_info: ExitInfo,
        secrets: list[str],
    ) -> ExecutionResult:
        assert isinstance(outcome, _RoveOutcome)
        return _decide(outcome.finished, returncode, exit_info, secrets)


def _decide(
    finished: dict[str, Any] | None, returncode: int, exit_info: ExitInfo, secrets: list[str]
) -> ExecutionResult:
    """终态由 worker 判定：run_finished 是 Rove 的声明（reason），returncode 是事实（facts），两者一致才采信声明。

    exit_info 是沙箱对这次退出的观测（本地的 -9 和容器的 137 是同一件事，OOM 只有容器知道）。
    纯函数：不碰进程和数据库，失败矩阵可以直接表驱动测试。
    """
    facts = exit_info.facts()
    if finished is not None and finished.get("exit_code") == returncode:
        reason = str(finished.get("reason") or f"exit_{returncode}")
        if returncode == 0:
            return ExecutionResult(success=True, message=f"[rove] {reason}")
        detail = finished.get("detail") or ""
        kind = ROVE_EXIT_KINDS.get(returncode, FailureKind.UNKNOWN)  # 约定外的退出码：fail closed
        return ExecutionResult(
            success=False,
            message=f"[rove] {reason}: {detail}".rstrip(": "),
            failure=Failure(kind, reason, facts),
        )

    # 声明缺失或与事实不符：Rove 的话不可信，只按平台自己的观测分类
    if finished is None:
        message = f"[rove] {exit_info.cause}，没有 run_finished"
        reason = "no_run_finished"
    else:
        claimed = sanitize(f"{finished.get('reason')}/{finished.get('exit_code')}", secrets)
        message = f"[rove] {exit_info.cause}，与 run_finished({claimed}) 不符，以退出码为准"
        reason = "run_finished_mismatch"
        facts["claimed"] = claimed  # 留作证据：Rove 当时说了什么

    return ExecutionResult(
        success=False,
        message=message,
        failure=classify_abnormal_exit(exit_info, reason, facts),
    )
