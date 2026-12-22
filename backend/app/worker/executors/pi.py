"""Pi 执行器：把一次 `pi --mode rpc` 子进程包装成 SandboxedAgentExecutor。

工作区、恢复拷贝、venv、沙箱启停、产物与测试由 SandboxedAgentExecutor 负责；
本文件负责 Pi 协议特有的部分：
  - 启动前在 `.houston-env/pi/agent/` 安全写入 `models.json`（只引用 `$HOUSTON_LLM_TOKEN`，不落明文凭证）与 `settings.json`
  - RPC 模式启动：stdin 发 `{"id":"p1","type":"prompt","message":...}`，读到 `agent_settled` 后关闭 stdin 等退出
  - 将 Pi 的 JSONL 事件翻译为平台已有事件类型（`run_started` / `tool_call` / `tool_result` / `assistant_text` / `usage` / `compaction` / `checkpoint` / `run_finished`）
  - 每次 `turn_end` 安全读取 `.houston-env/pi/session.jsonl` 校验并存库；恢复 / 多轮时用库中校验过的版本写回并用 `--session` 续跑
  - 终态判定不依赖退出码（Pi 模型调用失败时退出码仍为 0），以最后一条 assistant 消息的 `stopReason` / `errorMessage` 与 `agent_settled` 为准

已知限制：Pi CLI 没有最大步数限制，由平台 `task_timeout` 和代理的 token 上限兜底。
"""

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.services.artifacts import ENV_DIR
from app.services.llm_access import LlmAccess
from app.services.llm_providers import model_limits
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

PI_AGENT_DIR_PARTS = (ENV_DIR, "pi", "agent")
PI_MODELS_FILE_PARTS = (*PI_AGENT_DIR_PARTS, "models.json")
PI_SETTINGS_FILE_PARTS = (*PI_AGENT_DIR_PARTS, "settings.json")
PI_SESSION_FILE_PARTS = (ENV_DIR, "pi", "session.jsonl")

PI_AGENT_DIR_ARG = "/".join(PI_AGENT_DIR_PARTS)
PI_SESSION_ARG = "/".join(PI_SESSION_FILE_PARTS)

TOKEN_ENV_KEY = "HOUSTON_LLM_TOKEN"
SECRET_ENV_KEYS = (TOKEN_ENV_KEY,)

# 写入 .houston-env/pi/agent/settings.json 的默认配置（与镜像里的 /opt/houston/pi/settings.json 保持一致）
DEFAULT_PI_SETTINGS: dict[str, Any] = {
    "quietStartup": True,
    "enableAnalytics": False,
    "defaultThinkingLevel": "high",
    "compaction": {"enabled": True},
    "retry": {
        "enabled": True,
        "maxRetries": 3,
        "baseDelayMs": 2000,
        "maxAgentDelayMs": 60000,
    },
}

# Pi 协议中已知但无需转发落库的事件（不含 message_update：其 text_delta 走临时流式通道直推前端），不计入 dropped
KNOWN_IGNORED_TYPES = frozenset({
    "session",
    "turn_start",
    "message_start",
    "tool_execution_update",
    "compaction_start",
    "entry_appended",
    "queue_update",
    "bash_execution_update",
})

# 流式文本增量节流：攒够 80ms 或 120 字符推一次 Redis，兼顾丝滑体感与低 pub/sub 频率
DELTA_FLUSH_INTERVAL = 0.08
DELTA_FLUSH_CHARS = 120
THINKING_FLUSH_INTERVAL = 0.15
THINKING_FLUSH_CHARS = 160

WORKSPACE_RESET_NOTICE = "注意：工作区已被重置，你之前在工作区里做的文件改动已经丢失，请先检查当前工作区状态。"
CRASH_RESUME_PROMPT = "你之前的执行被中断了，请检查当前工作区状态后继续完成任务。"

_HTTP_STATUS_RE = re.compile(r"^\s*(\d{3})\b")
_CONFIG_HINTS = ("authentication_error", "permission_error", "invalid_request_error", "houston:")
_TRANSIENT_HINTS = (
    "rate_limit_error",
    "overloaded_error",
    "api_error",
    "timeout",
    "timed out",
    "connection error",
    "econnrefused",
    "econnreset",
    "etimedout",
    "socket hang up",
    "fetch failed",
)


@dataclass
class PiOutcome(AgentOutcome):
    saw_agent_end: bool = False
    saw_settled: bool = False
    aborted: bool = False
    last_stop_reason: str | None = None
    last_error_message: str | None = None
    last_assistant_text: str = ""
    prompt_error: str | None = None


class PiExecutor(SandboxedAgentExecutor):
    name = "pi"
    secret_env_keys = SECRET_ENV_KEYS

    @staticmethod
    def _resolve_model(llm: LlmAccess | None) -> str:
        if llm is not None:
            return llm.model
        return os.environ.get("LLM_MODEL_ID", "default")

    @staticmethod
    def _resolve_base_url(llm: LlmAccess | None) -> str:
        if llm is not None:
            return settings.llm_proxy_url
        return os.environ.get("LLM_BASE_URL", settings.llm_proxy_url)

    async def prepare_agent_files(
        self, ctx: ExecutionContext, workspace: Path, resume: ResumeState | None
    ) -> None:
        """启动前用防软链接写盘方式生成 models.json 和 settings.json。凭证只写环境变量名，绝不落盘。"""
        model = self._resolve_model(ctx.llm)
        limits = model_limits(model)
        model_entry: dict[str, Any] = {
            "id": model,
            "name": model,
            "reasoning": limits.reasoning,
            "input": ["text"],
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            "contextWindow": limits.context_window,
            "maxTokens": limits.max_tokens,
        }
        if limits.reasoning:
            # 启用 adaptive thinking + output_config.effort（已实测 DeepSeek Anthropic 端点和代理白名单均放行）
            model_entry["compat"] = {"forceAdaptiveThinking": True}
        models_doc = {
            "providers": {
                "houston": {
                    "baseUrl": self._resolve_base_url(ctx.llm),
                    "api": "anthropic-messages",
                    "apiKey": f"${TOKEN_ENV_KEY}",
                    "models": [model_entry],
                }
            }
        }
        pi_settings = {**DEFAULT_PI_SETTINGS, "defaultThinkingLevel": settings.pi_thinking_level}
        models_bytes = json.dumps(models_doc, ensure_ascii=False, indent=2).encode("utf-8")
        settings_bytes = json.dumps(pi_settings, ensure_ascii=False, indent=2).encode("utf-8")
        await asyncio.to_thread(checkpoint_files.write_workspace_file, workspace, PI_MODELS_FILE_PARTS, models_bytes)
        await asyncio.to_thread(checkpoint_files.write_workspace_file, workspace, PI_SETTINGS_FILE_PARTS, settings_bytes)

    def build_command(self, ctx: ExecutionContext, resume: ResumeState | None) -> list[str]:
        model = self._resolve_model(ctx.llm)
        limits = model_limits(model)
        cmd = [
            *self.command,
            "--agent-dir", PI_AGENT_DIR_ARG,
            "--session", PI_SESSION_ARG,
            "--model", f"houston/{model}",
        ]
        if limits.reasoning and settings.pi_thinking_level != "off":
            cmd += ["--thinking", settings.pi_thinking_level]
        return cmd

    @staticmethod
    def build_env(llm: LlmAccess | None = None) -> dict[str, str]:
        """白名单：只传语言、PI_OFFLINE=1 和代理凭证；绝不继承 worker 的 DATABASE_URL 或其他密钥。"""
        env = {
            "LANG": "C.UTF-8",
            "PYTHONUTF8": "1",
            "PI_OFFLINE": "1",
        }
        if llm is not None:
            env[TOKEN_ENV_KEY] = llm.token
        elif "LLM_API_KEY" in os.environ:
            env[TOKEN_ENV_KEY] = os.environ["LLM_API_KEY"]
        return env

    async def write_resume_state(self, ctx: ExecutionContext, workspace: Path, resume: ResumeState) -> None:
        """把数据库里校验过的会话文件覆盖写回工作区（工作区里原有那份可能已被 Agent 篡改）。"""
        await asyncio.to_thread(
            checkpoint_files.write_workspace_file, workspace, PI_SESSION_FILE_PARTS, resume.checkpoint.data
        )
        payload = {
            "type": "resumed",
            "seq": resume.checkpoint.seq,
            "step": resume.checkpoint.step,
            "workspace_reset": not resume.workspace_reused,
            "follow_up": resume.follow_up is not None,
        }
        await ctx.emit("resumed", summarize_event(payload), payload)

    def _build_prompt_message(self, ctx: ExecutionContext, resume: ResumeState | None) -> str:
        if resume is None:
            return self._fresh_prompt(ctx)
        body = resume.follow_up if resume.follow_up is not None else CRASH_RESUME_PROMPT
        if not resume.workspace_reused:
            return f"{WORKSPACE_RESET_NOTICE}\n\n{body}"
        return body

    async def send_input(
        self, proc: asyncio.subprocess.Process, ctx: ExecutionContext, resume: ResumeState | None
    ) -> None:
        """RPC 模式发一条 prompt JSONL 命令并保持 stdin 打开，等读到 agent_settled 后在 pump_events 里关闭。"""
        assert proc.stdin is not None
        message = self._build_prompt_message(ctx, resume)
        record = json.dumps({"id": "p1", "type": "prompt", "message": message}, ensure_ascii=False) + "\n"
        try:
            proc.stdin.write(record.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass  # Pi 启动即退出（如参数错误），交给 returncode 与 decide 处理

    async def pump_events(
        self, proc: asyncio.subprocess.Process, ctx: ExecutionContext, secrets: list[str], workspace: Path
    ) -> PiOutcome:
        tools = ToolSpans(agent_name=self.name)
        try:
            return await self._pump_loop(proc, ctx, secrets, workspace, tools)
        finally:
            tools.close()

    async def _pump_loop(
        self,
        proc: asyncio.subprocess.Process,
        ctx: ExecutionContext,
        secrets: list[str],
        workspace: Path,
        tools: ToolSpans,
    ) -> PiOutcome:
        assert proc.stdout is not None
        outcome = PiOutcome()
        model = self._resolve_model(ctx.llm)
        started_emitted = False
        turn_step = 0
        ckpt_seq = 0
        delta_buf: list[str] = []
        delta_chars = 0
        last_delta_flush = 0.0
        thinking_buf: list[str] = []
        thinking_chars = 0
        last_thinking_flush = 0.0

        async def flush_delta(*, force: bool = False) -> None:
            nonlocal delta_chars, last_delta_flush
            if not delta_buf or ctx.stream_delta is None:
                return
            now = time.monotonic()
            if not force and delta_chars < DELTA_FLUSH_CHARS and (now - last_delta_flush) < DELTA_FLUSH_INTERVAL:
                return
            chunk = sanitize("".join(delta_buf), secrets)
            delta_buf.clear()
            delta_chars = 0
            last_delta_flush = now
            if chunk:
                await ctx.stream_delta("assistant_delta", chunk)

        async def flush_thinking(*, force: bool = False) -> None:
            nonlocal thinking_chars, last_thinking_flush
            if not thinking_buf or ctx.stream_delta is None:
                return
            now = time.monotonic()
            if not force and thinking_chars < THINKING_FLUSH_CHARS and (now - last_thinking_flush) < THINKING_FLUSH_INTERVAL:
                return
            chunk = sanitize("".join(thinking_buf), secrets)
            thinking_buf.clear()
            thinking_chars = 0
            last_thinking_flush = now
            if chunk:
                await ctx.stream_delta("thinking_delta", chunk)

        def clear_stream_buffers() -> None:
            nonlocal delta_chars, thinking_chars
            delta_buf.clear()
            delta_chars = 0
            thinking_buf.clear()
            thinking_chars = 0

        def close_stdin() -> None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()

        while True:
            try:
                line = await proc.stdout.readline()
            except ValueError:
                outcome.dropped += 1
                continue
            if not line:
                close_stdin()
                return outcome

            # agent_settled 之后继续排空 stdout 到 EOF，避免 Pi 退出前卡在满 pipe 上，但不再转发
            if outcome.saw_settled or outcome.prompt_error is not None:
                continue

            try:
                event = json.loads(line)
            except ValueError:
                outcome.dropped += 1
                continue
            if not isinstance(event, dict):
                outcome.dropped += 1
                continue
            ev_type = event.get("type")
            if not isinstance(ev_type, str):
                outcome.dropped += 1
                continue

            if ev_type in KNOWN_IGNORED_TYPES:
                continue

            if ev_type == "message_update":
                sub = event.get("assistantMessageEvent")
                if isinstance(sub, dict):
                    sub_type = sub.get("type")
                    delta = sub.get("delta")
                    if sub_type == "text_delta" and isinstance(delta, str) and delta:
                        thinking_buf.clear()
                        thinking_chars = 0
                        delta_buf.append(delta)
                        delta_chars += len(delta)
                        await flush_delta()
                    elif sub_type == "thinking_delta" and isinstance(delta, str) and delta:
                        thinking_buf.append(delta)
                        thinking_chars += len(delta)
                        await flush_thinking()
                continue

            if ev_type == "response":
                if event.get("command") == "prompt" and event.get("success") is False:
                    err = event.get("error") or "prompt command failed"
                    outcome.prompt_error = sanitize(str(err), secrets)
                    close_stdin()
                continue

            if ev_type == "agent_start":
                if not started_emitted:
                    started_emitted = True
                    payload = sanitize({"type": "run_started", "model": model, "agent": "pi"}, secrets)
                    await ctx.emit("run_started", summarize_event(payload), payload)
                continue

            if ev_type == "tool_execution_start":
                clear_stream_buffers()
                payload = sanitize(
                    {
                        "type": "tool_call",
                        "call_id": str(event.get("toolCallId") or ""),
                        "name": str(event.get("toolName") or ""),
                        "args": event.get("args") if isinstance(event.get("args"), dict) else {},
                    },
                    secrets,
                )
                tools.on_event(payload)
                await ctx.emit("tool_call", summarize_event(payload), payload)
                continue

            if ev_type == "tool_execution_end":
                output_text = _extract_tool_output(event.get("result"))
                payload = sanitize(
                    {
                        "type": "tool_result",
                        "call_id": str(event.get("toolCallId") or ""),
                        "name": str(event.get("toolName") or ""),
                        "is_error": bool(event.get("isError")),
                        "preview": output_text,
                        "duration_ms": event.get("durationMs"),
                    },
                    secrets,
                )
                tools.on_event(payload)
                await ctx.emit("tool_result", summarize_event(payload), payload)
                continue

            if ev_type == "message_end":
                msg = event.get("message")
                if isinstance(msg, dict) and msg.get("role") == "assistant":
                    # 权威正文马上落库，清掉未发出的残余增量缓冲
                    clear_stream_buffers()
                    stop_reason = msg.get("stopReason")
                    if isinstance(stop_reason, str):
                        outcome.last_stop_reason = stop_reason
                    err_msg = msg.get("errorMessage")
                    outcome.last_error_message = sanitize(str(err_msg), secrets) if err_msg else None

                    text = _extract_assistant_text(msg.get("content"))
                    if text:
                        # 保留原文给 on_decided 统一 sanitize 一次，避免截断后缀被二次截断导致前端去重失效
                        outcome.last_assistant_text = text
                        text_payload = sanitize({"type": "assistant_text", "text": text}, secrets)
                        await ctx.emit("assistant_text", summarize_event(text_payload), text_payload)

                    usage_payload = _extract_usage(msg.get("usage"))
                    if usage_payload is not None:
                        usage_payload = sanitize(usage_payload, secrets)
                        await ctx.emit("usage", summarize_event(usage_payload), usage_payload)
                continue

            if ev_type == "compaction_end":
                payload = sanitize({"type": "compaction", "reason": event.get("reason") or "compaction"}, secrets)
                await ctx.emit("compaction", summarize_event(payload), payload)
                continue

            if ev_type == "auto_retry_start":
                attempt = event.get("attempt")
                err_text = event.get("errorMessage") or event.get("error") or ""
                msg_line = sanitize(f"[pi] 模型调用重试（第 {attempt} 次）：{err_text}".rstrip("："), secrets)
                await ctx.emit("log", msg_line)
                continue

            if ev_type == "auto_retry_end":
                ok = event.get("success")
                msg_line = sanitize(f"[pi] 模型重试结束（success={ok}）", secrets)
                await ctx.emit("log", msg_line)
                continue

            if ev_type == "turn_end":
                msg = event.get("message")
                stop_reason = msg.get("stopReason") if isinstance(msg, dict) else None
                # 失败的 LLM 调用（如 401/429）不存检查点，避免把坏状态或空轮次写进检查点表
                if stop_reason != "error":
                    turn_step += 1
                    ckpt_seq += 1
                    reason = await self._ingest_session_checkpoint(ctx, workspace, seq=ckpt_seq, step=turn_step)
                    cp_payload: dict[str, Any] = {
                        "type": "checkpoint",
                        "seq": ckpt_seq,
                        "step": turn_step,
                        "stored": reason is None,
                    }
                    if reason is not None:
                        cp_payload["not_stored_reason"] = sanitize(reason, secrets)
                    await ctx.emit("checkpoint", summarize_event(cp_payload), cp_payload)
                continue

            if ev_type == "agent_end":
                outcome.saw_agent_end = True
                continue

            if ev_type == "agent_settled":
                outcome.saw_settled = True
                outcome.aborted = bool(event.get("aborted"))
                close_stdin()
                continue

            # 未认识的事件类型：计入 dropped，不原样落库
            outcome.dropped += 1

    async def _ingest_session_checkpoint(
        self, ctx: ExecutionContext, workspace: Path, *, seq: int, step: int
    ) -> str | None:
        if ctx.save_checkpoint is None:
            return "未启用"
        try:
            verified = await asyncio.to_thread(
                checkpoint_files.read_jsonl_checkpoint, workspace, PI_SESSION_FILE_PARTS
            )
        except checkpoint_files.CheckpointRejected as e:
            return str(e)
        try:
            stored = await ctx.save_checkpoint(seq, step, verified.data, verified.sha256)
        except Exception as e:
            return f"写库失败：{type(e).__name__}"
        return None if stored else "未写入（attempt 已不是当前持有者，或重复的 seq）"

    def decide(
        self,
        outcome: AgentOutcome,
        returncode: int,
        exit_info: ExitInfo,
        secrets: list[str],
    ) -> ExecutionResult:
        assert isinstance(outcome, PiOutcome)
        return _decide_pi(outcome, returncode, exit_info, secrets)

    async def on_decided(
        self,
        ctx: ExecutionContext,
        outcome: AgentOutcome,
        result: ExecutionResult,
        returncode: int,
        secrets: list[str],
    ) -> None:
        """合成平台的 run_finished 事件，供前端展示最终回复卡片或失败原因。"""
        assert isinstance(outcome, PiOutcome)
        reason = "completed" if result.success else (result.failure.reason if result.failure else "unknown")
        detail = "" if result.success else (outcome.last_error_message or outcome.prompt_error or result.message)
        payload: dict[str, Any] = {
            "type": "run_finished",
            "reason": reason,
            "exit_code": returncode,
            "detail": detail,
        }
        if result.success and outcome.last_assistant_text:
            payload["final_text"] = outcome.last_assistant_text
        payload = sanitize(payload, secrets)
        await ctx.emit("run_finished", summarize_event(payload), payload)


def _extract_assistant_text(content: Any) -> str:
    """只拼 assistant 消息里的 text 块；thinking 和 toolCall 块不转发。"""
    if not isinstance(content, list):
        return ""
    parts = [
        b["text"]
        for b in content
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"]
    ]
    return "\n".join(parts)


def _extract_tool_output(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            parts = [
                b["text"]
                for b in content
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
            ]
            if parts:
                return "\n".join(parts)
        return json.dumps(result, ensure_ascii=False)
    return str(result)


def _extract_usage(usage: Any) -> dict[str, Any] | None:
    if not isinstance(usage, dict):
        return None
    inp = usage.get("input", 0)
    out = usage.get("output", 0)
    cache_read = usage.get("cacheRead", 0)
    cache_write = usage.get("cacheWrite", 0)
    if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (inp, out, cache_read, cache_write)):
        return None
    if inp == out == cache_read == cache_write == 0:
        return None
    return {
        "type": "usage",
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
    }


def _classify_pi_error(error_message: str | None) -> tuple[FailureKind, str]:
    """根据 Pi 的 errorMessage 分类失败原因：优先认开头的 HTTP 状态码，其次认错误类型/关键字，拿不准一律 UNKNOWN。"""
    if not error_message:
        return FailureKind.UNKNOWN, "llm_error"
    if m := _HTTP_STATUS_RE.match(error_message):
        code = int(m.group(1))
        if code in (400, 401, 403):
            return FailureKind.CONFIG, f"http_{code}"
        if code == 429:
            return FailureKind.UPSTREAM_TRANSIENT, "rate_limited"
        if 500 <= code < 600:
            return FailureKind.UPSTREAM_TRANSIENT, f"http_{code}"
        return FailureKind.UNKNOWN, f"http_{code}"
    low = error_message.lower()
    if any(h in low for h in _CONFIG_HINTS):
        return FailureKind.CONFIG, "config_error"
    if any(h in low for h in _TRANSIENT_HINTS):
        return FailureKind.UPSTREAM_TRANSIENT, "upstream_transient"
    return FailureKind.UNKNOWN, "llm_error"


def _decide_pi(
    outcome: PiOutcome, returncode: int, exit_info: ExitInfo, secrets: list[str]
) -> ExecutionResult:
    """Pi 的纯函数终态判定表（4.6）：不碰进程和数据库，表驱动测试直接调用。"""
    facts = exit_info.facts()
    if outcome.last_stop_reason is not None:
        facts["stop_reason"] = outcome.last_stop_reason

    if outcome.prompt_error is not None:
        err = sanitize(outcome.prompt_error, secrets)
        return ExecutionResult(
            success=False,
            message=f"[pi] prompt 被拒绝：{err}",
            failure=Failure(FailureKind.CONFIG, "prompt_rejected", facts),
        )

    if not (outcome.saw_settled or outcome.saw_agent_end):
        return ExecutionResult(
            success=False,
            message=f"[pi] {exit_info.cause}，没有 agent_settled",
            failure=classify_abnormal_exit(exit_info, "no_agent_settled", facts),
        )

    if outcome.aborted or outcome.last_stop_reason == "aborted":
        return ExecutionResult(
            success=False,
            message="[pi] 执行被意外中止（aborted）",
            failure=Failure(FailureKind.UNKNOWN, "aborted", facts),
        )

    if outcome.last_stop_reason == "length":
        return ExecutionResult(
            success=False,
            message="[pi] 达到输出长度上限（max_tokens）",
            failure=Failure(FailureKind.AGENT_INCOMPLETE, "max_tokens", facts),
        )

    if outcome.last_stop_reason == "error":
        err = sanitize(outcome.last_error_message or "", secrets)
        kind, reason = _classify_pi_error(err)
        msg = f"[pi] 模型调用失败（{reason}）：{err}".rstrip("：")
        return ExecutionResult(
            success=False,
            message=msg,
            failure=Failure(kind, reason, facts),
        )

    if returncode == 0 and outcome.saw_settled and outcome.last_stop_reason == "stop":
        return ExecutionResult(success=True, message="[pi] completed")

    reason = f"unexpected_exit_{returncode}" if returncode != 0 else f"unexpected_stop_{outcome.last_stop_reason or 'none'}"
    return ExecutionResult(
        success=False,
        message=f"[pi] 异常结束：{exit_info.cause}（stop_reason={outcome.last_stop_reason}）",
        failure=classify_abnormal_exit(exit_info, reason, facts),
    )
