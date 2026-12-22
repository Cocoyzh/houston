"""S2-D3 容器沙箱验收测试：真的起容器，假 Rove 从 Agent 视角检查自己被关在什么样的笼子里。

需要 docker（Colima）；没有就整个文件 skip。镜像在 session fixture 里构建一次，有缓存，之后很快。

两条原则：
- 断言"看不到 X"时总要配一个"看得到 Y"（工作区里的 marker）：挂载整个失败时什么都看不到，
  只断言前者会让测试在最糟的情况下也通过。
- 工作区必须在 ~/houston-workspaces 下：Colima 只把这个目录共享给 VM，pytest 的 tmp_path
  （/var/folders/...）在 VM 里根本不存在。
"""
import asyncio
import json
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from app.worker.executors.base import ExecutionContext
from app.worker.executors.pi import PiExecutor
from app.worker.executors.rove import RoveExecutor
from app.worker.failures import FailureKind
from app.worker.sandbox import DockerSandbox
from tests.executors.test_rove_executor import SECRET, TIMEOUT, Recorder, wait_until

HERE = Path(__file__).parent
REPO = HERE.parents[2]
BASE_IMAGE = "houston-sandbox-base:test"
TEST_IMAGE = "houston-sandbox-test:latest"
PREFIX = "houston-test"
FAKE = ["python", "/opt/houston/fake_rove.py"]


def _docker_ok() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


pytestmark = pytest.mark.skipif(not _docker_ok(), reason="docker 不可用（先 colima start）")


def docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True)


@pytest.fixture(scope="session")
def test_image() -> str:
    for cmd in (
        ["docker", "build", "-q", "-f", str(REPO / "docker/sandbox.Dockerfile"), "--target", "base",
         "-t", BASE_IMAGE, str(REPO / "docker")],
        ["docker", "build", "-q", "-f", str(HERE / "sandbox-test.Dockerfile"),
         "--build-arg", f"BASE={BASE_IMAGE}", "-t", TEST_IMAGE, str(HERE)],
    ):
        r = subprocess.run(cmd, capture_output=True, text=True)
        assert r.returncode == 0, f"构建测试镜像失败：{r.stderr}"
    return TEST_IMAGE


@pytest.fixture
def ws_root():
    root = Path.home() / "houston-workspaces" / "_pytest" / uuid.uuid4().hex
    root.mkdir(parents=True)
    yield root
    shutil.rmtree(root, ignore_errors=True)


def make(ws_root: Path, image: str, mode: str, *extra: str, kill_grace: float = 1.0, **box_kw):
    rec = Recorder()
    ctx = ExecutionContext(task_id=uuid.uuid4(), attempt=1, title="t",
                           prompt="修一下 bug\n第二行 'quote' $HOME", emit=rec)
    box = DockerSandbox(image, workspace_root=ws_root, prefix=PREFIX, **box_kw)
    ex = RoveExecutor(command=[*FAKE, mode, *extra], workspace_root=ws_root,
                      kill_grace=kill_grace, sandbox=box)
    ws = ws_root / str(ctx.task_id) / str(ctx.attempt)
    return ex, ctx, rec, ws


def leftover_containers(task_id: uuid.UUID) -> list[str]:
    out = docker("ps", "-aq", "--filter", f"label={PREFIX}.task_id={task_id}").stdout
    return out.split()


# ---------- 正常路径：事件、prompt、退出码都能穿过 docker CLI ----------

async def test_events_flow_through_container(ws_root, test_image):
    ex, ctx, rec, _ = make(ws_root, test_image, "ok")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert result.success, result.message
    for t in ("tool_call", "tool_result", "usage", "assistant_text"):
        assert t in rec.types(), f"{t} 没有转发：{rec.types()}"
    assert leftover_containers(ctx.task_id) == [], "正常结束后容器没删"


async def test_agent_python_is_the_workspace_venv(ws_root, test_image):
    """P0.5：Rove 启动前在工作区里建 venv，PATH 上的 python / pip 是它的；装进去的包测试命令也能用，
    跟着工作区留到下一轮；venv 不进 patch。"""
    ex, ctx, rec, ws = make(ws_root, test_image, "venv_probe")
    ctx.test_command = "python -c 'import houston_dep; print(houston_dep.X)'"
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert result.success, result.message
    probe = json.loads((ws / "probe.json").read_text())
    assert probe == {"prefix": "/workspace/.houston-env/venv", "virtual_env": "/workspace/.houston-env/venv"}
    assert (ws / ".houston-env/venv/pyvenv.cfg").is_file()
    assert "from-venv" in (ws.with_name("1.artifacts") / "test_output.txt").read_text()
    patch = (ws.with_name("1.artifacts") / "patch.diff").read_text()
    files = [line for line in patch.splitlines() if line.startswith("diff --git")]
    assert files == ["diff --git a/probe.json b/probe.json"], files
    assert any("建好了依赖环境" in m for _, m, _ in rec.events), rec.events


async def test_agent_reported_failure_in_container(ws_root, test_image):
    ex, ctx, _, _ = make(ws_root, test_image, "agent_failed")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert not result.success and "max_steps" in result.message, result.message


# ---------- 笼子本身：从 Agent 视角看 ----------

async def test_sandbox_confinement(ws_root, test_image, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", SECRET)
    monkeypatch.setenv("DATABASE_URL", "postgresql://prod")
    host_paths = [str(REPO / "backend" / ".env"), str(REPO), str(Path.home() / ".ssh"),
                  "/var/run/docker.sock", str(ws_root)]
    ex, ctx, _, ws = make(ws_root, test_image, "sandbox_probe", *host_paths,
                          memory="256m", pids_limit=64, cpus=0.5)
    ws.mkdir(parents=True)
    (ws / "marker.txt").write_text("visible")

    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert result.success, result.message
    p = json.loads((ws / "sandbox.json").read_text())

    # 正对照：挂载生效、prompt 和 key 都送到了
    assert p["marker"] == "visible", f"工作区没挂进去：{p['marker']}"
    assert p["cwd"] == "/workspace"
    assert p["prompt"] == ctx.prompt
    assert p["llm_key"] == SECRET, "key 没送进容器（-e 只写名字时值来自 docker CLI 的环境）"

    # 身份与权力
    assert p["uid"] != 0 and p["euid"] != 0, "容器里是 root"
    assert int(p["cap_eff"], 16) == 0, f"还有有效 capability：{p['cap_eff']}"
    assert int(p["cap_bnd"], 16) == 0, f"capability 上限没清空，setuid 程序还能拿回来：{p['cap_bnd']}"
    assert p["no_new_privs"] == "1"

    # 资源上限（cgroup v2 的文件）
    assert p["memory_max"] == str(256 << 20)
    assert p["swap_max"] == "0", "memory-swap 没设成等于 memory，能用 swap 续命"
    assert p["pids_max"] == "64"
    assert p["cpu_max"].split()[0] == "50000", f"cpus=0.5 应是 50000/100000：{p['cpu_max']}"

    # 文件系统
    assert not p["root_writable"] and not p["etc_writable"], "根文件系统可写"
    assert p["tmp_writable"], "/tmp 应是可写的 tmpfs（否则很多工具会坏）"
    assert p["home"] == "/tmp"

    # 看不到的东西
    assert not any(p["host_paths_visible"].values()), f"容器里看得到宿主机路径：{p['host_paths_visible']}"
    assert "workspace" in p["parent_listing"] and "Users" not in p["parent_listing"], \
        "../.. 应该停在容器自己的根目录"
    # 白名单而不是"找 pytest"：探针自己的 argv 里就有 _pytest 目录名，黑名单会误报
    strangers = [c for c in p["procs"] if not c.startswith(("/sbin/docker-init", "python /opt/houston/"))]
    assert strangers == [], f"容器里看得到别的进程（PID 命名空间没隔离）：{strangers}"
    assert "DATABASE_URL" not in p["env"], "worker 的环境变量漏进了容器"


def test_secret_not_in_docker_argv(ws_root):
    """key 只以变量名出现在 argv（ps 人人可见）里；值走 docker CLI 的环境。"""
    box = DockerSandbox("img", workspace_root=ws_root, prefix=PREFIX)
    task_id = uuid.uuid4()
    run = box.prepare(task_id, 1, ws_root / str(task_id) / "1")
    args = run.docker_args(["rove", "run"], {"LLM_API_KEY": SECRET, "LANG": "C.UTF-8"}, ("LLM_API_KEY",))
    assert not any(SECRET in a for a in args)
    assert "LLM_API_KEY" in args and "LANG=C.UTF-8" in args
    assert sum(a == "--mount" for a in args) == 1, "只允许一个挂载：工作区"


@pytest.mark.parametrize("bad", ["../../etc", "x,dst=/etc", "not-a-uuid"])
def test_prepare_rejects_bad_task_id(ws_root, bad):
    box = DockerSandbox("img", workspace_root=ws_root, prefix=PREFIX)
    with pytest.raises(ValueError):
        box.prepare(bad, 1, ws_root / bad / "1")


def test_prepare_rejects_workspace_outside_root(ws_root):
    box = DockerSandbox("img", workspace_root=ws_root, prefix=PREFIX)
    task_id = uuid.uuid4()
    with pytest.raises(ValueError):
        box.prepare(task_id, 1, Path.home())


# ---------- 资源攻击 ----------

async def test_fork_bomb_hits_pids_limit(ws_root, test_image):
    ex, ctx, _, ws = make(ws_root, test_image, "fork_bomb", pids_limit=32)
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert result.success, result.message
    forks = json.loads((ws / "forks.json").read_text())
    assert forks["error"] is not None and forks["spawned"] < 32, forks


async def test_tmpfs_quota(ws_root, test_image):
    ex, ctx, _, ws = make(ws_root, test_image, "fill_tmp", tmpfs_size="16m", memory="256m")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert result.success, result.message
    fill = json.loads((ws / "fill.json").read_text())
    assert fill["error"] == "OSError" and fill["written"] <= 16 << 20, fill


async def test_oom_is_reported(ws_root, test_image):
    ex, ctx, _, _ = make(ws_root, test_image, "oom", memory="64m")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert not result.success
    assert "OOM" in result.message, result.message
    assert result.failure.kind == FailureKind.OOM and not result.failure.retryable  # 失败矩阵第 6 行
    assert result.failure.facts["oom_killed"] is True
    assert leftover_containers(ctx.task_id) == []


async def test_tool_oom_then_sigterm_is_not_reported_as_oom(ws_root, test_image):
    """失败矩阵第 8 行：工具先被 OOM 杀掉，Rove 之后死于 SIGTERM。

    OOMKilled 是容器级粘性标记，只说明"曾经有进程被 OOM 杀过"。退出码 143 = SIGTERM，
    而 OOM killer 发的是 SIGKILL，所以死因不可能是 OOM，不能报成 OOM。
    """
    ex, ctx, _, _ = make(ws_root, test_image, "child_oom", "sigterm", memory="64m")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert not result.success
    assert "SIGTERM" in result.message, f"死因是 SIGTERM，却报成了：{result.message}"
    assert result.failure.kind == FailureKind.UNKNOWN, "外部 SIGTERM、原因不明：fail closed"
    assert result.failure.facts["oom_killed"] is True, "OOM 是附加事实，证据要留着"
    assert result.failure.facts["signal"] == "SIGTERM"


async def test_tool_oom_then_agent_incomplete(ws_root, test_image):
    """失败矩阵第 8 行的另一种：工具 OOM 后 Rove 报 max_steps。死因以 Rove 的声明为准（和退出码一致）。"""
    ex, ctx, _, _ = make(ws_root, test_image, "child_oom", "max_steps", memory="64m")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert result.failure.kind == FailureKind.AGENT_INCOMPLETE
    assert result.failure.reason == "max_steps"
    assert result.failure.facts["oom_killed"] is True


async def test_tool_oom_but_agent_completes(ws_root, test_image):
    """失败矩阵第 7 行：工具被 OOM 杀了，Rove 照常完成 → succeeded，另记一条 log 让人看到。"""
    ex, ctx, rec, _ = make(ws_root, test_image, "child_oom", "ok", memory="64m")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert result.success and result.failure is None, result.message
    tool = [p for t, _, p in rec.events if t == "tool_result"]
    assert tool and tool[0]["preview"] == "returncode=-9", f"子进程应该被 OOM 杀掉：{tool}"
    assert any(t == "log" and "OOM" in m for t, m, _ in rec.events), rec.events


# ---------- 退出码：容器里的信号死亡是 128+N，docker 自己的错误是 125 ----------

async def test_sigkill_inside_container(ws_root, test_image):
    ex, ctx, _, _ = make(ws_root, test_image, "sigkill")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert not result.success
    assert "SIGKILL" in result.message, f"--init 下自杀应是 137：{result.message}"


async def test_finished_then_sigterm_in_container(ws_root, test_image):
    ex, ctx, _, _ = make(ws_root, test_image, "finished_then_sigterm")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert not result.success, "143 是事实，run_finished(completed) 只是声明"


async def test_missing_image_is_docker_error(ws_root):
    ex, ctx, _, _ = make(ws_root, "houston-no-such-image:nope", "ok")
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert not result.success
    assert "125" in result.message and "docker" in result.message, result.message
    assert result.failure.kind == FailureKind.SANDBOX  # 失败矩阵第 9 行
    assert result.failure.reason == "docker_exit_125"


# ---------- 取消：停的是容器，不是 docker CLI ----------

@pytest.mark.parametrize("mode", ["hang", "hang_stubborn"])
async def test_cancel_stops_container(ws_root, test_image, mode):
    ex, ctx, _, ws = make(ws_root, test_image, mode, kill_grace=1.0)
    task = asyncio.create_task(ex.run(ctx))
    try:
        pids = ws / "pids"
        assert await wait_until(lambda: pids.exists() and pids.read_text(), 15), "假 Rove 没起来"
        name = f"{PREFIX}-{ctx.task_id}-{ctx.attempt}"
        labels = json.loads(docker("inspect", "--format", "{{json .Config.Labels}}", name).stdout)
        assert labels[f"{PREFIX}.managed"] == "1"
        assert labels[f"{PREFIX}.task_id"] == str(ctx.task_id)

        started = time.monotonic()
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=15)
        assert task in done, "取消后 run() 没结束"
        with pytest.raises(asyncio.CancelledError):
            task.result()
        elapsed = time.monotonic() - started
        assert leftover_containers(ctx.task_id) == [], "取消后容器还在：多半只杀了 docker CLI"
        assert elapsed < 1.0 + 8, f"stop 升级到 SIGKILL 太慢：{elapsed:.1f}s"
    finally:
        task.cancel()
        for cid in leftover_containers(ctx.task_id):
            docker("rm", "-f", cid)


# ---------- 产物（S2-D4）：测试命令也跑在笼子里 ----------

async def test_test_command_runs_in_container(ws_root, test_image):
    ex, ctx, rec, ws = make(ws_root, test_image, "edit")
    ctx.test_command = "id -u; echo HOME=$HOME; echo key=${LLM_API_KEY:-none}"
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert result.success, result.message

    out = ws.with_name(f"{ws.name}.artifacts")
    tests = (out / "test_output.txt").read_text()
    assert "10001" in tests, f"测试命令不是以容器里的非 root 用户跑的：{tests}"
    assert "HOME=/tmp" in tests and "key=none" in tests, tests
    patch = (out / "patch.diff").read_text()
    assert "+    return a + b" in patch and "backdoor.py" in patch
    assert leftover_containers(ctx.task_id) == [], "跑完测试后容器没删"


# ---------- PiExecutor 在只读容器 + HOME=/tmp 下启动与事件流 ----------

FAKE_PI_CMD = ["python", "/opt/houston/fake_pi.py"]


async def test_pi_runs_in_readonly_container_with_tmp_home(ws_root, test_image):
    rec = Recorder()
    ctx = ExecutionContext(task_id=uuid.uuid4(), attempt=1, title="pi-box", prompt="检查沙箱", emit=rec)
    box = DockerSandbox(test_image, workspace_root=ws_root, prefix=PREFIX)
    ex = PiExecutor(command=[*FAKE_PI_CMD, "sandbox_probe"], workspace_root=ws_root, kill_grace=1.0, sandbox=box)
    ws = ws_root / str(ctx.task_id) / str(ctx.attempt)

    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT * 3)
    assert result.success, result.message
    probe = json.loads((ws / "sandbox_pi.json").read_text())
    assert probe["uid"] == 10001
    assert probe["home"] == "/tmp"
    assert probe["cwd"] == "/workspace"
    assert probe["pi_offline"] == "1"
    assert probe["root_writable"] is False
    assert probe["tmp_writable"] is True
    assert probe["models_exists"] is True
    assert probe["settings_exists"] is True
    assert probe["prompt"] == "检查沙箱"
    assert "run_started" in rec.types() and "run_finished" in rec.types()
    # patch 不含 .houston-env/pi/
    patch = (ws.with_name(f"{ws.name}.artifacts") / "patch.diff").read_text()
    assert ".houston-env" not in patch and "sandbox_pi.json" in patch
    assert leftover_containers(ctx.task_id) == [], "Pi 容器结束后没删"
