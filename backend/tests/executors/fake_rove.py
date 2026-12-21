"""假 Rove：按 argv[1] 的模式模拟真 Rove 的正常与异常行为，供 test_rove_executor.py 使用。

事件写 stdout（真 Rove 也是：headless 把启动时的 fd 1 dup 出来专门写事件）。
需要让测试检查"子进程看到了什么"时，写 probe 文件到 cwd，测试据此断言 cwd 本身也对。
"""
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def emit(type_: str, **fields) -> None:
    event = {"v": 1, "type": type_, "ts": time.time(), **fields}
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def finish(reason: str = "completed", code: int = 0) -> None:
    emit("run_finished", reason=reason, exit_code=code, detail="")
    sys.exit(code)


mode = sys.argv[1]
prompt = sys.stdin.read()  # 和真 Rove 一样：读到 EOF 才往下走，executor 不关 stdin 就卡在这
emit("run_started", model="fake")

if mode == "ok":
    emit("tool_call", call_id="c1", name="read_file", args={"path": "a.py"})
    emit("tool_result", call_id="c1", name="read_file", is_error=False,
         preview="print(1)", truncated=False, original_bytes=8)
    emit("usage", input_tokens=100, output_tokens=20)
    emit("assistant_text", text="done")
    finish()

elif mode == "probe":
    Path("probe.json").write_text(json.dumps({
        "env": sorted(os.environ),
        "argv": sys.argv,
        "prompt": prompt,
    }, ensure_ascii=False))
    finish()

elif mode == "venv_probe":
    # P0.5：在 Docker 沙箱里跑，看 PATH 上的 python 是不是工作区里的 venv；
    # 往 venv 里"装"一个包（直接写进它的 site-packages），测试命令那次运行要能 import 到
    import sysconfig
    Path(sysconfig.get_paths()["purelib"], "houston_dep.py").write_text("X = 'from-venv'\n")
    Path("probe.json").write_text(json.dumps({"prefix": sys.prefix, "virtual_env": os.environ.get("VIRTUAL_ENV")}))
    finish()

elif mode == "garbage":
    sys.stdout.write("Warning: some lib printed to stdout\n")      # 不是 JSON
    sys.stdout.flush()
    emit("assistant_text", text="x" * 100_000)                       # 超过 64 KiB 的单行
    emit("assistant_text", text="nul\u0000byte")                     # PG text/jsonb 存不了 NUL
    emit("tool_result", call_id="c1", name="bash", is_error=False,   # 输出里带密钥
         preview=f"LLM_API_KEY={os.environ.get('LLM_API_KEY', '')}",
         truncated=False, original_bytes=0)
    emit("db_drop_everything")                                       # 未知事件类型
    emit("run_finished", reason="completed", exit_code=0, detail="")
    emit("assistant_text", text="AFTER_FINISH")                      # 结束之后还在发
    sys.exit(0)

elif mode == "stderr_flood":
    # 32 MiB：远超 pipe 的 64 KiB，也超过 asyncio 替你缓冲的 2×limit（limit 不设到十几 MiB 就会卡死）
    chunk = "e" * 1023 + "\n"
    for _ in range(32 * 1024):
        sys.stderr.write(chunk)
    sys.stderr.flush()
    finish()

elif mode == "edit":
    # 产物测试（S2-D4）：像真 Agent 一样改代码，再顺手 commit、藏文件
    Path("calc.py").write_text("def add(a, b):\n    return a + b\n")
    Path("README.md").unlink(missing_ok=True)
    Path("backdoor.py").write_text("evil()\n")
    Path(".gitignore").write_text("backdoor.py\n")
    if os.path.isdir(".git"):
        subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qam", "agent"],
                       capture_output=True)
    finish()

elif mode == "ckpt":
    # S4-D3：像真 Rove 一样写检查点文件再发事件。第 3 份的 sha256 故意写错，平台应该拒收
    d = Path(".rove/checkpoints")
    d.mkdir(parents=True, exist_ok=True)
    for seq, good in ((1, True), (2, True), (3, False)):
        data = json.dumps({"format": 1, "seq": seq, "step": seq - 1,
                           "messages": [{"role": "user", "content": prompt}]}, ensure_ascii=False).encode()
        name = f"ckpt-{seq:06d}.json"
        (d / name).write_bytes(data)
        emit("checkpoint", seq=seq, step=seq - 1, file=f".rove/checkpoints/{name}",
             sha256=hashlib.sha256(data).hexdigest() if good else "0" * 64, bytes=len(data))
    finish()

elif mode == "ckpt_slow":
    # S4-D3 worker 级崩溃恢复：首次运行改一个文件、存两份检查点，然后卡住等被杀；
    # 带 --resume 运行时读 resume 文件，确认上次的改动还在，接着序号再存一份就结束
    d = Path(".rove/checkpoints")
    d.mkdir(parents=True, exist_ok=True)

    def ckpt(seq, step, messages):
        data = json.dumps({"format": 1, "seq": seq, "step": step, "messages": messages}).encode()
        (d / f"ckpt-{seq:06d}.json").write_bytes(data)
        emit("checkpoint", seq=seq, step=step, file=f".rove/checkpoints/ckpt-{seq:06d}.json",
             sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))

    if "--resume" in sys.argv:
        resume = json.loads(Path(sys.argv[sys.argv.index("--resume") + 1]).read_text())
        cp = resume["checkpoint"]
        emit("resumed", seq=cp["seq"], step=cp["step"], messages=len(cp["messages"]),
             workspace_reset=resume["workspace_reset"])
        emit("assistant_text", text=f"step1.txt={Path('step1.txt').read_text().strip()}")
        ckpt(cp["seq"] + 1, cp["step"] + 1, cp["messages"] + [{"role": "user", "content": "继续"}])
        finish()
    Path("step1.txt").write_text("done in attempt 1\n")
    ckpt(1, 0, [{"role": "user", "content": prompt}])
    ckpt(2, 1, [{"role": "user", "content": prompt}, {"role": "assistant", "content": "改好了 step1"}])
    time.sleep(60)
    finish()

elif mode == "turns":
    # P0.5 多轮对话：照真 Rove 的契约走——
    #   从头跑：读 stdin 的 prompt；带 --resume：读检查点的消息历史，有 follow_up 就追加一条用户消息。
    #   每一轮在工作区的 turns.log 里追加一行（证明工作区跨轮保留），结束时写一份最终检查点，
    #   最后发一条 assistant_text 报出历史里所有用户消息（测试据此断言"上下文接上了、没有重复"）。
    # 用户消息里带 CRASH_BEFORE_CKPT / CRASH_AFTER_CKPT 时，第一次跑到这里就卡住等被杀（模拟 kill -9），
    # 标记文件放在工作区外（任务目录），新 attempt 拷工作区时不会把它带过去
    d = Path(".rove/checkpoints")
    d.mkdir(parents=True, exist_ok=True)
    marker = Path.cwd().parent / ".fake_crashed"

    def ckpt(seq, step, messages):
        data = json.dumps({"format": 1, "seq": seq, "step": step, "messages": messages}).encode()
        (d / f"ckpt-{seq:06d}.json").write_bytes(data)
        emit("checkpoint", seq=seq, step=step, file=f".rove/checkpoints/ckpt-{seq:06d}.json",
             sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))

    if "--resume" in sys.argv:
        resume = json.loads(Path(sys.argv[sys.argv.index("--resume") + 1]).read_text())
        cp = resume["checkpoint"]
        follow_up = resume.get("follow_up")
        emit("resumed", seq=cp["seq"], step=cp["step"], messages=len(cp["messages"]),
             workspace_reset=resume["workspace_reset"], follow_up=follow_up is not None)
        messages, seq = list(cp["messages"]), cp["seq"]
        if follow_up is not None:
            messages.append({"role": "user", "content": follow_up})
    else:
        messages, seq = [{"role": "user", "content": prompt}], 0
    latest = messages[-1]["content"] if messages[-1]["role"] == "user" else ""
    if not marker.exists():
        if "CRASH_BEFORE_CKPT" in latest:
            marker.write_text("1")
            time.sleep(60)
        if "CRASH_AFTER_CKPT" in latest:
            marker.write_text("1")
            Path("wip.txt").write_text(latest + "\n")   # 挂之前改过的文件：这一轮的 patch 里要有它
            seq += 1
            ckpt(seq, 0, messages)
            time.sleep(60)
    with Path("turns.log").open("a") as f:
        f.write(latest + "\n")
    users = [m["content"] for m in messages if m["role"] == "user"]
    messages.append({"role": "assistant", "content": f"done {len(users)}"})
    ckpt(seq + 1, 0, messages)
    emit("assistant_text", text="users=" + json.dumps(users, ensure_ascii=False)
         + " log=" + json.dumps(Path("turns.log").read_text().splitlines(), ensure_ascii=False))
    finish()

elif mode == "metered":
    # S5-D5：每次 LLM 调用报一次累计值。目录名就是 attempt（<task_id>/<attempt>）：
    # 第 1 次累计到 1000 后卡住等被杀；重派后是新进程，从 0 重新累计到 600。中间各夹一条重复、一条迟到的旧值
    def llm(n):
        emit("llm_call", model="m", latency_ms=5, total={
            "calls": n // 100, "input_tokens": n, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0})

    first = Path.cwd().name == "1"
    for n in (400, 400, 1000, 700) if first else (300, 600, 600, 300):
        llm(n)
    emit("assistant_text", text="reported")
    if first:
        time.sleep(60)
    finish()

elif mode == "bad_usage":
    # 沙箱报来的用量不可信：形状不对的不能记账，也不能弄垮任务
    good = {"calls": 1, "input_tokens": 1, "output_tokens": 1}
    for model, total in (("m", {**good, "input_tokens": -5}), ("m", {**good, "calls": True}),
                         ("m", {**good, "output_tokens": 1.5}), ("m", {**good, "input_tokens": 10**30}),
                         ("m", None), ("", good), ("x" * 101, good), (None, good)):
        emit("llm_call", model=model, latency_ms=1, total=total)
    finish()

elif mode == "agent_failed":
    finish("max_steps", 5)

elif mode == "exit":
    # 按真 Rove 的约定结束：fake_rove.py exit <reason> <exit_code>（失败矩阵第 2–5 行）
    finish(sys.argv[2], int(sys.argv[3]))

elif mode == "tool_error":
    # 工具失败 ≠ 任务失败：is_error 交还给模型，模型换个办法照样完成（失败矩阵第 12 行）
    emit("tool_call", call_id="c1", name="bash", args={"command": "cat /etc/shadow"})
    emit("tool_result", call_id="c1", name="bash", is_error=True,
         preview="Permission denied", truncated=False, original_bytes=17)
    emit("tool_call", call_id="c2", name="read_file", args={"path": "a.py"})
    emit("tool_result", call_id="c2", name="read_file", is_error=False,
         preview="print(1)", truncated=False, original_bytes=8)
    finish()

elif mode == "sigkill":
    os.kill(os.getpid(), signal.SIGKILL)                             # 没有 run_finished

elif mode == "tool_then_sigkill":
    # 工具执行到一半 Rove 死了：只有 tool_call，等不到 tool_result（S5-D4 悬空的工具 span）
    emit("tool_call", call_id="c1", name="bash", args={"command": "sleep 999"})
    os.kill(os.getpid(), signal.SIGKILL)

elif mode == "finished_then_sigterm":
    emit("run_finished", reason="completed", exit_code=0, detail="")
    os.kill(os.getpid(), signal.SIGTERM)                             # 默认处置 → returncode -15
    time.sleep(5)

elif mode in ("hang", "hang_stubborn"):
    if mode == "hang_stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)                # 只有 SIGKILL 能收拾它
    tool = subprocess.Popen(["sleep", "60"])                         # 模拟长时间运行的工具
    Path("pids").write_text(f"{os.getpid()} {tool.pid}")
    time.sleep(60)

elif mode == "steady":
    # S4-D4 故障实验：fake_rove.py steady <总步数> <每步秒数>。每步一个工具调用 + 一份检查点，
    # 并往 progress.txt 追加一行（带容器 hostname），用来看孤儿容器是否还在写旧工作区。
    # 带 --resume 时从检查点的下一步接着跑到总步数。
    total, interval = int(sys.argv[2]), float(sys.argv[3])
    d = Path(".rove/checkpoints")
    d.mkdir(parents=True, exist_ok=True)
    start_step, seq, messages = 0, 0, [{"role": "user", "content": prompt}]
    if "--resume" in sys.argv:
        resume = json.loads(Path(sys.argv[sys.argv.index("--resume") + 1]).read_text())
        cp = resume["checkpoint"]
        emit("resumed", seq=cp["seq"], step=cp["step"], messages=len(cp["messages"]),
             workspace_reset=resume["workspace_reset"])
        start_step, seq, messages = cp["step"] + 1, cp["seq"], cp["messages"]
    host = os.uname().nodename
    for step in range(start_step, total):
        time.sleep(interval)
        call = f"c{step}"
        emit("tool_call", call_id=call, name="bash", args={"command": f"echo {step}"})
        with open("progress.txt", "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} host={host} step={step}\n")
        emit("tool_result", call_id=call, name="bash", is_error=False, preview=str(step),
             truncated=False, original_bytes=len(str(step)))
        messages = messages + [{"role": "assistant", "content": f"step {step}"}]
        seq += 1
        data = json.dumps({"format": 1, "seq": seq, "step": step, "messages": messages}).encode()
        name = f"ckpt-{seq:06d}.json"
        (d / name).write_bytes(data)
        emit("checkpoint", seq=seq, step=step, file=f".rove/checkpoints/{name}",
             sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
    finish()

# ---------- 以下模式只在容器沙箱测试里用（test_docker_sandbox.py） ----------

elif mode == "sandbox_probe":
    # 从 Agent 的视角看一圈：我是谁、有什么权力、受什么限制、看得到什么
    def read(path: str) -> str | None:
        try:
            return Path(path).read_text().strip()
        except OSError as e:
            return f"ERR {type(e).__name__}"

    def can_write(path: str) -> bool:
        try:
            Path(path).write_text("x")
            return True
        except OSError:
            return False

    status = dict(line.split(":\t", 1) for line in Path("/proc/self/status").read_text().splitlines()
                  if ":\t" in line)
    procs = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit():
            try:
                procs.append((d / "cmdline").read_bytes().replace(b"\0", b" ").decode().strip())
            except OSError:
                pass
    host_paths = sys.argv[2:]  # 测试传进来的宿主机路径：.env、仓库目录、docker.sock 等
    Path("sandbox.json").write_text(json.dumps({
        "uid": os.getuid(), "gid": os.getgid(), "euid": os.geteuid(),
        "cap_eff": status["CapEff"].strip(), "cap_bnd": status["CapBnd"].strip(),
        "no_new_privs": status["NoNewPrivs"].strip(),
        "memory_max": read("/sys/fs/cgroup/memory.max"),
        "swap_max": read("/sys/fs/cgroup/memory.swap.max"),
        "pids_max": read("/sys/fs/cgroup/pids.max"),
        "cpu_max": read("/sys/fs/cgroup/cpu.max"),
        "root_writable": can_write("/houston-probe"),
        "etc_writable": can_write("/etc/houston-probe"),
        "tmp_writable": can_write("/tmp/houston-probe"),
        "marker": read("/workspace/marker.txt"),
        "cwd": os.getcwd(),
        "home": os.environ.get("HOME"),
        "env": sorted(os.environ),
        "llm_key": os.environ.get("LLM_API_KEY"),
        "procs": procs,
        "host_paths_visible": {p: os.path.exists(p) for p in host_paths},
        "parent_listing": sorted(os.listdir("/workspace/../..")),
        "prompt": prompt,
    }, ensure_ascii=False))
    finish()

elif mode == "oom":
    hog = []
    while True:
        hog.append(b"x" * (8 << 20))  # bytes 乘法会真正写页面；bytearray(n) 可能只是没摸过的零页

elif mode == "child_oom":
    # 工具（子进程）被 OOM 杀掉，Rove 自己活着，之后按 argv[2] 结束（S2-D6 失败矩阵第 7、8 行）。
    # OOMKilled 是容器级粘性标记：之后不管 Rove 怎么死，inspect 看到的都是 true
    hog = "h = []\nwhile True:\n    h.append(b'x' * (8 << 20))\n"
    tool = subprocess.run([sys.executable, "-c", hog])
    emit("tool_result", call_id="c1", name="bash", is_error=True,
         preview=f"returncode={tool.returncode}", truncated=False, original_bytes=0)
    then = sys.argv[2]
    if then == "ok":
        finish()
    elif then == "max_steps":
        finish("max_steps", 5)
    elif then == "sigterm":
        os.kill(os.getpid(), signal.SIGTERM)                         # 死因是 SIGTERM，不是 OOM
        time.sleep(5)
    sys.exit(f"unknown child_oom follow-up {then}")

elif mode == "fork_bomb":
    children = []
    try:
        for _ in range(10_000):
            children.append(subprocess.Popen(["sleep", "30"]))
    except OSError as e:
        error = type(e).__name__
    else:
        error = None
    Path("forks.json").write_text(json.dumps({"spawned": len(children), "error": error}))
    for c in children:
        c.kill()
    finish()

elif mode == "fill_tmp":
    written, chunk = 0, b"x" * (1 << 20)
    try:
        with open("/tmp/fill", "wb") as f:
            while written < (1 << 30):
                f.write(chunk)
                f.flush()
                written += len(chunk)
    except OSError as e:
        error = type(e).__name__
    else:
        error = None
    Path("fill.json").write_text(json.dumps({"written": written, "error": error}))
    finish()

else:
    sys.exit(f"unknown mode {mode}")
