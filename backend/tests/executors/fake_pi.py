"""假 Pi：按 RPC 协议读 stdin JSONL 命令、吐 Pi 格式 JSONL 事件，供 test_pi_executor.py 与容器测试使用。

用法：python fake_pi.py <mode> [--agent-dir ...] [--session ...] [--model ...]
"""

import json
import os
import signal
import sys
import time
from pathlib import Path


def emit(event: dict) -> None:
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def arg_value(flag: str, default: str = "") -> str:
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


def read_prompt_cmd() -> dict:
    line = sys.stdin.readline()
    if not line:
        return {}
    return json.loads(line)


def wait_stdin_eof() -> None:
    # 真 Pi 在 RPC 模式下收到 agent_settled 后由客户端关闭 stdin 才退出
    sys.stdin.read()


def append_session(session_path: Path, entry: dict) -> None:
    session_path.parent.mkdir(parents=True, exist_ok=True)
    with session_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        f.flush()


def init_session_if_missing(session_path: Path) -> None:
    if not session_path.is_file() or session_path.stat().st_size == 0:
        append_session(
            session_path,
            {"type": "session", "version": 3, "id": "fake-sess-1", "cwd": os.getcwd()},
        )


def assistant_msg(
    content: list[dict],
    *,
    stop_reason: str = "stop",
    error_message: str | None = None,
    usage: dict | None = None,
) -> dict:
    msg: dict = {
        "role": "assistant",
        "content": content,
        "stopReason": stop_reason,
        "usage": usage or {"input": 100, "output": 20, "cacheRead": 10, "cacheWrite": 0},
    }
    if error_message is not None:
        msg["errorMessage"] = error_message
    return msg


def settle(aborted: bool = False) -> None:
    emit({"type": "agent_end", "messages": []})
    emit({"type": "agent_settled", "aborted": aborted})
    wait_stdin_eof()


mode = sys.argv[1]
agent_dir = Path(arg_value("--agent-dir", ".houston-env/pi/agent"))
session_path = Path(arg_value("--session", ".houston-env/pi/session.jsonl"))
model = arg_value("--model", "houston/fake")

cmd = read_prompt_cmd()
prompt_msg = str(cmd.get("message", ""))

if mode == "prompt_rejected":
    emit({"id": cmd.get("id", "p1"), "type": "response", "command": "prompt", "success": False, "error": "Model not found: houston/bad"})
    wait_stdin_eof()
    sys.exit(0)

emit({"id": cmd.get("id", "p1"), "type": "response", "command": "prompt", "success": True, "data": {"disposition": "started"}})

if mode == "ok":
    init_session_if_missing(session_path)
    append_session(session_path, {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": prompt_msg}]}})
    emit({"type": "agent_start"})
    emit({"type": "turn_start"})
    emit({"type": "message_start", "message": {"role": "assistant", "content": []}})
    emit({"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta", "delta": "thinking..."}})
    emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "working..."}})
    m1 = assistant_msg([
        {"type": "thinking", "thinking": "secret chain of thought"},
        {"type": "toolCall", "id": "call_1", "name": "read", "arguments": {"path": "a.py"}},
    ], stop_reason="toolUse")
    emit({"type": "message_end", "message": m1})
    emit({"type": "tool_execution_start", "toolCallId": "call_1", "toolName": "read", "args": {"path": "a.py"}})
    emit({"type": "tool_execution_update", "toolCallId": "call_1", "toolName": "read", "partialResult": {}})
    emit({"type": "tool_execution_end", "toolCallId": "call_1", "toolName": "read",
          "result": {"content": [{"type": "text", "text": "print(1)\n"}]}, "isError": False, "durationMs": 5})
    append_session(session_path, {"type": "message", "message": m1})
    emit({"type": "turn_end", "message": m1, "toolResults": []})

    emit({"type": "compaction_start"})
    emit({"type": "compaction_end", "reason": "threshold"})
    emit({"type": "auto_retry_start", "attempt": 1, "errorMessage": "429 temporary"})
    emit({"type": "auto_retry_end", "success": True})

    m2 = assistant_msg([
        {"type": "thinking", "thinking": "internal"},
        {"type": "text", "text": "All fixed!"},
    ], stop_reason="stop", usage={"input": 150, "output": 30, "cacheRead": 50, "cacheWrite": 5})
    emit({"type": "message_end", "message": m2})
    append_session(session_path, {"type": "message", "message": m2})
    emit({"type": "turn_end", "message": m2, "toolResults": []})
    settle()
    sys.exit(0)

elif mode == "probe":
    init_session_if_missing(session_path)
    models_text = (agent_dir / "models.json").read_text() if (agent_dir / "models.json").is_file() else ""
    settings_text = (agent_dir / "settings.json").read_text() if (agent_dir / "settings.json").is_file() else ""
    Path("probe.json").write_text(json.dumps({
        "env": sorted(os.environ),
        "token_present": bool(os.environ.get("HOUSTON_LLM_TOKEN")),
        "pi_offline": os.environ.get("PI_OFFLINE"),
        "argv": sys.argv,
        "cmd": cmd,
        "models_json": json.loads(models_text) if models_text else None,
        "models_raw": models_text,
        "settings_json": json.loads(settings_text) if settings_text else None,
        "session_existed_lines": len(session_path.read_text().splitlines()),
        "cwd": os.getcwd(),
    }, ensure_ascii=False))
    emit({"type": "agent_start"})
    m = assistant_msg([{"type": "text", "text": "probed"}])
    emit({"type": "message_end", "message": m})
    append_session(session_path, {"type": "message", "message": m})
    emit({"type": "turn_end", "message": m, "toolResults": []})
    settle()
    sys.exit(0)

elif mode == "garbage":
    init_session_if_missing(session_path)
    tok = os.environ.get("HOUSTON_LLM_TOKEN", "")
    sys.stdout.write("not json garbage\n")
    sys.stdout.flush()
    emit({"type": "agent_start"})
    emit({"type": "unknown_evil_event", "payload": "boom"})
    emit({"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {"command": "env"}})
    emit({"type": "tool_execution_end", "toolCallId": "c1", "toolName": "bash",
          "result": {"content": [{"type": "text", "text": f"HOUSTON_LLM_TOKEN={tok}\x00end"}]},
          "isError": False, "durationMs": 2})
    m = assistant_msg([{"type": "text", "text": "x" * 100_000 + "\x00" + tok}])
    emit({"type": "message_end", "message": m})
    append_session(session_path, {"type": "message", "message": m})
    emit({"type": "turn_end", "message": m, "toolResults": []})
    emit({"type": "agent_end", "messages": []})
    emit({"type": "agent_settled", "aborted": False})
    emit({"type": "message_end", "message": assistant_msg([{"type": "text", "text": "AFTER_SETTLED"}])})
    wait_stdin_eof()
    sys.exit(0)

elif mode == "tool_error":
    init_session_if_missing(session_path)
    emit({"type": "agent_start"})
    emit({"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {"command": "false"}})
    emit({"type": "tool_execution_end", "toolCallId": "c1", "toolName": "bash",
          "result": {"content": [{"type": "text", "text": "exit status 1"}]}, "isError": True, "durationMs": 3})
    m = assistant_msg([{"type": "text", "text": "recovered"}])
    emit({"type": "message_end", "message": m})
    append_session(session_path, {"type": "message", "message": m})
    emit({"type": "turn_end", "message": m, "toolResults": []})
    settle()
    sys.exit(0)

elif mode == "length":
    emit({"type": "agent_start"})
    m = assistant_msg([{"type": "text", "text": "cut off..."}], stop_reason="length")
    emit({"type": "message_end", "message": m})
    emit({"type": "turn_end", "message": m, "toolResults": []})
    settle()
    sys.exit(0)

elif mode in ("error_401", "error_400", "error_429", "error_503", "error_unknown"):
    err_map = {
        "error_401": '401 {"type":"error","error":{"type":"authentication_error","message":"Houston: invalid credential"}}',
        "error_400": '400 {"type":"error","error":{"type":"invalid_request_error","message":"Houston: token limit reached"}}',
        "error_429": '429 {"type":"error","error":{"type":"rate_limit_error","message":"Rate limit exceeded"}}',
        "error_503": '503 {"type":"error","error":{"type":"api_error","message":"Service unavailable"}}',
        "error_unknown": "something completely unexpected happened",
    }
    emit({"type": "agent_start"})
    m = assistant_msg([], stop_reason="error", error_message=err_map[mode], usage={"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0})
    emit({"type": "message_end", "message": m})
    emit({"type": "turn_end", "message": m, "toolResults": []})
    settle()
    sys.exit(0)

elif mode == "aborted":
    emit({"type": "agent_start"})
    m = assistant_msg([], stop_reason="aborted")
    emit({"type": "message_end", "message": m})
    emit({"type": "turn_end", "message": m, "toolResults": []})
    settle(aborted=True)
    sys.exit(0)

elif mode == "no_settled":
    emit({"type": "agent_start"})
    sys.exit(0)

elif mode == "sigkill":
    emit({"type": "agent_start"})
    os.kill(os.getpid(), signal.SIGKILL)

elif mode == "tool_then_sigkill":
    emit({"type": "agent_start"})
    emit({"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {"command": "sleep 999"}})
    os.kill(os.getpid(), signal.SIGKILL)

elif mode == "ckpt_slow":
    # 首次运行：写 step1.txt 和 2 个 turn 的会话文件后挂起等被杀；
    # 恢复运行：会话文件已存在（由 worker 从 DB 覆盖写回），检查 step1.txt 和恢复提示后追加第 3 个 turn 并结束
    resumed = session_path.is_file() and session_path.stat().st_size > 0
    emit({"type": "agent_start"})
    if resumed:
        existing_entries = [json.loads(l) for l in session_path.read_text().splitlines() if l.strip()]
        append_session(session_path, {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": prompt_msg}]}})
        step1 = Path("step1.txt").read_text().strip() if Path("step1.txt").is_file() else "MISSING"
        m = assistant_msg([{"type": "text", "text": f"resumed_entries={len(existing_entries)} step1.txt={step1} prompt={prompt_msg}"}])
        emit({"type": "message_end", "message": m})
        append_session(session_path, {"type": "message", "message": m})
        emit({"type": "turn_end", "message": m, "toolResults": []})
        settle()
        sys.exit(0)

    init_session_if_missing(session_path)
    Path("step1.txt").write_text("done in attempt 1\n")
    append_session(session_path, {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": prompt_msg}]}})
    m1 = assistant_msg([{"type": "text", "text": "turn 1 done"}], stop_reason="toolUse")
    emit({"type": "message_end", "message": m1})
    append_session(session_path, {"type": "message", "message": m1})
    emit({"type": "turn_end", "message": m1, "toolResults": []})
    m2 = assistant_msg([{"type": "text", "text": "turn 2 done"}], stop_reason="toolUse")
    emit({"type": "message_end", "message": m2})
    append_session(session_path, {"type": "message", "message": m2})
    emit({"type": "turn_end", "message": m2, "toolResults": []})
    time.sleep(60)
    settle()
    sys.exit(0)

elif mode == "turns":
    # 多轮对话与中途崩溃测试：从 session.jsonl 读历史用户消息，追加当前 prompt_msg，写入 turns.log
    marker = Path.cwd().parent / ".fake_pi_crashed"
    init_session_if_missing(session_path)
    entries = [json.loads(l) for l in session_path.read_text().splitlines() if l.strip()]
    prev_users = [
        b["text"]
        for e in entries
        if e.get("type") == "message" and e.get("message", {}).get("role") == "user"
        for b in e["message"].get("content", [])
        if isinstance(b, dict) and b.get("type") == "text"
    ]
    emit({"type": "agent_start"})
    if not marker.exists():
        if "CRASH_BEFORE_CKPT" in prompt_msg:
            marker.write_text("1")
            time.sleep(60)
        if "CRASH_AFTER_CKPT" in prompt_msg:
            marker.write_text("1")
            Path("wip.txt").write_text(prompt_msg + "\n")
            append_session(session_path, {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": prompt_msg}]}})
            m_wip = assistant_msg([{"type": "text", "text": "wip"}], stop_reason="toolUse")
            emit({"type": "message_end", "message": m_wip})
            append_session(session_path, {"type": "message", "message": m_wip})
            emit({"type": "turn_end", "message": m_wip, "toolResults": []})
            time.sleep(60)

    append_session(session_path, {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": prompt_msg}]}})
    with Path("turns.log").open("a", encoding="utf-8") as f:
        f.write(prompt_msg + "\n")
    all_users = prev_users + [prompt_msg]
    text = "users=" + json.dumps(all_users, ensure_ascii=False) + " log=" + json.dumps(Path("turns.log").read_text().splitlines(), ensure_ascii=False)
    m = assistant_msg([{"type": "text", "text": text}])
    emit({"type": "message_end", "message": m})
    append_session(session_path, {"type": "message", "message": m})
    emit({"type": "turn_end", "message": m, "toolResults": []})
    settle()
    sys.exit(0)

elif mode == "sandbox_probe":
    init_session_if_missing(session_path)
    def can_write(path: str) -> bool:
        try:
            Path(path).write_text("x")
            return True
        except OSError:
            return False

    Path("sandbox_pi.json").write_text(json.dumps({
        "uid": os.getuid(),
        "home": os.environ.get("HOME"),
        "cwd": os.getcwd(),
        "pi_offline": os.environ.get("PI_OFFLINE"),
        "root_writable": can_write("/pi-root-probe"),
        "tmp_writable": can_write("/tmp/pi-tmp-probe"),
        "models_exists": (agent_dir / "models.json").is_file(),
        "settings_exists": (agent_dir / "settings.json").is_file(),
        "prompt": prompt_msg,
    }, ensure_ascii=False))
    emit({"type": "agent_start"})
    m = assistant_msg([{"type": "text", "text": "sandbox ok"}])
    emit({"type": "message_end", "message": m})
    append_session(session_path, {"type": "message", "message": m})
    emit({"type": "turn_end", "message": m, "toolResults": []})
    settle()
    sys.exit(0)

else:
    sys.exit(f"unknown mode {mode}")
