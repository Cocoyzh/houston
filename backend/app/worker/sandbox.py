"""执行沙箱：Rove 进程跑在哪里、受什么限制（S2-D3）。

执行器只关心"启动一个命令、往 stdin 写 prompt、读 stdout、结束时收拾干净"；沙箱决定这个命令跑在哪：

- LocalSandbox：宿主机子进程（D2 的做法）。env 白名单 + cwd + 独立进程组，
  和 worker 同一个用户、同一个内核视图——**不是隔离边界**，只给开发和执行器逻辑测试用。
- DockerSandbox：每次运行一个容器。非 root、丢弃全部 capability、no-new-privileges、
  只读根 + 限额 tmpfs、CPU/内存/进程数上限、只挂载本次的工作区。这才是隔离边界。

网络（P0-3）：默认 `--network none`，只有回环。需要调模型的运行（egress=True）单独建一个网络：
internal（没有到外面的路由）+ isolated 网关（宿主机在这个网络里没有 IP，连不到宿主机上的服务），
成员只有沙箱和 LLM 代理，代理是唯一的出口。一次 attempt 一个网络，结束就删：重派后旧容器即使还活着也出不去。

一次运行对应一个 SandboxRun：start → （执行器读 stdout）→ stop。stop 幂等、任何时刻可调。
"""

import asyncio
import contextlib
import ipaddress
import json
import logging
import math
import os
import random
import re
import shutil
import signal
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from app.services.artifacts import VENV_DIR

LINE_LIMIT = 1 << 20  # 单行上限 1 MiB；Rove 的 assistant_text / tool_call.args 不截断，会超过默认 64 KiB
FIXED_PATH = "/usr/local/bin:/usr/bin:/bin"  # 本地模式：不含 "." 和工作区，防止被植入同名可执行文件
CONTAINER_WORKSPACE = "/workspace"
CONTAINER_HOME = "/tmp"  # tmpfs：工具缓存（pip、git 等）随容器消失，不混进工作区产物
# Agent 装的依赖（P0.5）：venv 放在工作区里，跟着工作区跨轮保留。排在 PATH 最前，pip / python 都是它的。
# 不用 pip --user（PYTHONUSERBASE）：用户目录在 sys.path 里排在系统 site-packages 前面，
# Agent 装一个旧版 httpx 就能盖掉 Rove 自己的依赖；venv 影响不到 Rove，Rove 的入口脚本写死了 /usr/local/bin/python3.13
CONTAINER_VENV = f"{CONTAINER_WORKSPACE}/{VENV_DIR}"
IMAGE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"  # python:3.13-slim 的默认 PATH
PROXY_ALIAS = "proxy"  # 代理在每个任务网络里的名字，和 settings.llm_proxy_url 的主机名对应
# 自己指定子网，不用 Docker 默认地址池：默认池只够分大约 31 个网络（实测第 28 个失败），
# 并发任务加上残留网络很快会用完。/28 有 16 个地址，成员只有沙箱和代理两个，够用
NETWORK_PREFIXLEN = 28
NETWORK_CREATE_TRIES = 8  # 随机挑的子网和已有网络重叠时换一个再试

logger = logging.getLogger("app.worker.sandbox")


class SandboxNetworkError(RuntimeError):
    """建不起沙箱网络（地址用完、代理容器不存在、dockerd 出错）。归为 SANDBOX 类失败。"""

# docker run 自己的错误码（容器根本没跑起来），与 Rove 的退出码区分开
DOCKER_EXIT_CAUSES = {
    125: "docker 无法启动容器（镜像不存在、参数错误或 dockerd 不可用）",
    126: "容器内命令无法执行",
    127: "容器内找不到命令",
}

_NAME_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


@dataclass(frozen=True)
class ExitInfo:
    """沙箱对一次退出的观测（S2-D6）：分开的事实，而不是拼好的一句话，执行器才能按组合判断。

    oom_killed 是容器级粘性标记："曾经有进程被 OOM 杀过"，不代表死因；
    oom_is_cause 才是"Agent 本身死于 OOM"。
    """

    returncode: int
    signal: str | None = None     # 致死信号名（本地 -N、容器 128+N）；正常退出为 None
    oom_killed: bool = False
    oom_is_cause: bool = False
    stopped_by_us: bool = False   # 是不是我们 stop 的（取消、读循环出错）
    docker_error: bool = False    # 125/126/127：容器根本没跑起来
    cause: str = ""               # 给人看的一句话

    def facts(self) -> dict[str, Any]:
        return {
            "exit_code": self.returncode,
            "signal": self.signal,
            "oom_killed": self.oom_killed,
            "stopped_by_us": self.stopped_by_us,
        }


def _signal_name(signum: int) -> str:
    try:
        return signal.Signals(signum).name
    except ValueError:
        return f"signal {signum}"


async def _run_quiet(*argv: str, timeout: float) -> tuple[int | None, bytes]:
    """跑一条辅助命令（docker stop/inspect/rm），返回 (退出码, stdout)。超时返回 (None, b"")。"""
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return None, b""
    return proc.returncode, out


class SandboxRun(ABC):
    """一次运行的沙箱实例。"""

    @abstractmethod
    async def start(
        self, argv: list[str], *, env: dict[str, str], secret_keys: tuple[str, ...], stderr: IO[bytes]
    ) -> asyncio.subprocess.Process:
        """启动 argv。env 是给 Agent 的变量（不含 PATH/HOME，由沙箱决定）；secret_keys 里的值不得出现在任何 argv 中。"""

    @abstractmethod
    async def stop(self, proc: asyncio.subprocess.Process, grace: float) -> None:
        """收拾干净：Agent 及其启动的所有工具都要结束。先 SIGTERM，超过 grace 再 SIGKILL。"""

    @abstractmethod
    def exit_info(self, returncode: int) -> ExitInfo:
        """把 returncode 连同沙箱知道的证据整理成 ExitInfo。须在 stop() 之后调用（容器的 OOM 证据在 stop 里取）。"""


class Sandbox(ABC):
    """沙箱工厂：executor 持有一个，每次运行 prepare 出一个 SandboxRun。"""

    # 沙箱里 Agent 用的 venv 的路径（P0.5）。None：这种沙箱不提供（本地子进程沙箱只给开发用，PATH 是固定的）
    venv: str | None = None

    @abstractmethod
    def prepare(self, task_id: uuid.UUID, attempt: int, workspace: Path, *, egress: bool = False) -> SandboxRun:
        """egress=True：这次运行要调模型，需要能连到 LLM 代理。False：完全断网（跑测试就是这种）。"""

    async def stop_previous_attempts(self, task_id: uuid.UUID, attempt: int) -> bool:
        """S4-D5：停掉这个任务更早的 attempt 在本机留下的执行（worker 被 kill -9 时没执行 stop 的孤儿）。

        返回 True 表示"确认本机上已经没有了"，调用方才能拷它的工作区；False 表示不知道，别拷。
        只管本机：上一个 attempt 跑在别的机器上时这里找不到它，那边的孤儿要靠那台机器自己的 reconcile。
        默认（本地子进程沙箱）返回 True：子进程没有可以按任务查找的标记，找不到孤儿。本地沙箱只用于开发。
        """
        return True


# ---------------------------------------------------------------- 本地子进程


class LocalSandbox(Sandbox):
    def prepare(self, task_id: uuid.UUID, attempt: int, workspace: Path, *, egress: bool = False) -> SandboxRun:
        # 宿主机子进程没有网络隔离，egress 无从谈起
        return _LocalRun(workspace)


class _LocalRun(SandboxRun):
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace

    async def start(self, argv, *, env, secret_keys, stderr):
        # 可执行文件在可信的 worker 环境里解析成绝对路径：子进程的 PATH 是固定值，找不到用户装的 rove
        exe = argv[0] if os.path.isabs(argv[0]) else (shutil.which(argv[0]) or argv[0])
        return await asyncio.create_subprocess_exec(
            exe,
            *argv[1:],
            cwd=self.workspace,
            env={**env, "PATH": FIXED_PATH, "HOME": str(self.workspace)},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr,
            start_new_session=True,  # setsid：Rove 自成一组，pgid == proc.pid，killpg 能带走它启动的工具
            limit=LINE_LIMIT,
        )

    async def stop(self, proc, grace):
        """收拾整个进程组：Rove 自己 + 它启动的工具。

        Rove 已退出时组里可能还有残留的后台工具，直接 SIGKILL；
        Rove 还活着（被取消 / 读循环出错）则先 SIGTERM 给它机会写 run_finished，超过 grace 再 SIGKILL。
        组内已无进程时 killpg 抛 ProcessLookupError，忽略即可。
        """
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), grace)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()  # 回收，否则留下僵尸进程
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)  # Rove 退出了，但忽略 SIGTERM 的工具可能还在

    def exit_info(self, returncode):
        # 本地子进程看不到 cgroup 的 OOM 证据：被 OOM 杀也只是 -9
        if returncode < 0:
            sig = _signal_name(-returncode)
            return ExitInfo(returncode, signal=sig, cause=f"killed by {sig}")
        return ExitInfo(returncode, cause=f"exited with code {returncode}")


# ---------------------------------------------------------------- 容器


class DockerSandbox(Sandbox):
    """`docker run -i` 一个一次性容器。

    worker 的子进程只是 docker CLI，Rove 的父进程是 containerd-shim，和 worker 没有血缘：
    杀 CLI 不会停容器，所以收尾一律按容器名操作（stop → inspect → rm）。
    stdin/stdout/stderr 和退出码都经 CLI 原样透传，执行器读事件的逻辑不用改。
    """

    venv = CONTAINER_VENV

    def __init__(
        self,
        image: str,
        *,
        workspace_root: Path,
        prefix: str = "houston",
        cpus: float = 1.0,
        memory: str = "1g",
        pids_limit: int = 256,
        tmpfs_size: str = "64m",
        user: str = "10001:10001",
        docker: str = "docker",
        proxy_container: str | None = None,
        network_pool: str = "10.213.0.0/16",
    ) -> None:
        if not _NAME_PART.fullmatch(prefix):
            raise ValueError(f"非法的 sandbox prefix：{prefix!r}")
        if proxy_container is not None and not _NAME_PART.fullmatch(proxy_container):
            raise ValueError(f"非法的代理容器名：{proxy_container!r}")
        pool = ipaddress.ip_network(network_pool)
        if pool.version != 4 or pool.prefixlen > NETWORK_PREFIXLEN:
            raise ValueError(f"network_pool 要是 IPv4、至少 /{NETWORK_PREFIXLEN} 大：{network_pool}")
        root = Path(workspace_root).resolve()
        # --mount 的值是逗号分隔的 key=value；路径里出现逗号会被拆成额外的选项
        if "," in str(root):
            raise ValueError(f"workspace_root 不能含逗号：{root}")
        self.image = image
        self.workspace_root = root
        self.prefix = prefix
        self.cpus = cpus
        self.memory = memory
        self.pids_limit = pids_limit
        self.tmpfs_size = tmpfs_size
        self.user = user
        self.docker = docker
        self.proxy_container = proxy_container
        self.network_pool = pool

    def prepare(self, task_id: uuid.UUID, attempt: int, workspace: Path, *, egress: bool = False) -> SandboxRun:
        # 容器名和 bind mount 源路径都由 task_id 拼出来：只接受真正的 UUID 和非负整数
        task_id = uuid.UUID(str(task_id))
        if not isinstance(attempt, int) or attempt < 0:
            raise ValueError(f"非法的 attempt：{attempt!r}")
        workspace = Path(workspace).resolve()
        if workspace != self.workspace_root / str(task_id) / str(attempt):
            raise ValueError(f"工作区不在 workspace_root/<task_id>/<attempt>：{workspace}")
        # 没配代理就没有出口可接：不放行，照样断网。Rove 调模型会连不上，错误能看出是配置问题
        return _DockerRun(self, task_id, attempt, workspace, egress=egress and self.proxy_container is not None)

    async def stop_previous_attempts(self, task_id: uuid.UUID, attempt: int) -> bool:
        """按 label 找出这个任务 attempt 更小的容器，rm -f 掉。

        rm -f 而不是 stop：rm -f 对"在跑 / 已退出 / 已经不存在"都返回 0（experiments/s4d5/c1），
        rc=0 就是"现在没有了"，不用从 stderr 里区分 "No such container" 和真正的错误（_run_quiet 不留 stderr）。
        代价：没有宽限期直接 SIGKILL，也丢掉了孤儿的 docker logs 和退出状态。它已经是被放弃的执行，可以接受。
        只碰 attempt 更小的：认领后卡住、被回收又被别人认领的慢 worker 走到这里时，
        不能把新持有者的容器删掉——和 fencing 一个道理，只是这次挡的是数据库外的副作用。
        """
        code, out = await _run_quiet(
            self.docker, "ps", "-a", "--filter", f"label={self.prefix}.task_id={task_id}",
            "--format", f'{{{{.ID}}}} {{{{.Label "{self.prefix}.attempt"}}}}', timeout=15,
        )
        if code != 0:
            return False
        stale = []
        for line in out.decode(errors="replace").splitlines():
            cid, _, label = line.partition(" ")
            try:
                if int(label) < attempt:
                    stale.append(cid)
            except ValueError:
                continue  # 没有 attempt 标签的不是我们按这个格式起的，不碰
        if stale:
            code, _ = await _run_quiet(self.docker, "rm", "-f", *stale, timeout=30)
            if code != 0:
                return False
        # 容器没了，它的网络也一起删。删不掉不影响返回值（返回值只管"容器还在不在写工作区"），留给 sweep_networks
        for name in await self._older_networks(task_id, attempt):
            await self._remove_network(name)
        return True

    # ---------- 网络（P0-3） ----------

    async def _older_networks(self, task_id: uuid.UUID, attempt: int) -> list[str]:
        code, out = await _run_quiet(
            self.docker, "network", "ls", "--filter", f"label={self.prefix}.task_id={task_id}",
            "--format", f'{{{{.Name}}}} {{{{.Label "{self.prefix}.attempt"}}}}', timeout=15,
        )
        if code != 0:
            return []
        names = []
        for line in out.decode(errors="replace").splitlines():
            name, _, label = line.partition(" ")
            with contextlib.suppress(ValueError):
                if int(label) < attempt:
                    names.append(name)
        return names

    async def _create_network(self, name: str, task_id: uuid.UUID, attempt: int) -> None:
        """建这次运行的网络并接上代理。失败时自己收拾干净，再抛 SandboxNetworkError。"""
        assert self.proxy_container is not None
        subnets = list(self.network_pool.subnets(new_prefix=NETWORK_PREFIXLEN))
        for _ in range(NETWORK_CREATE_TRIES):
            subnet = random.choice(subnets)
            code, _ = await _run_quiet(
                self.docker, "network", "create",
                "--internal",                                                # 没有到外面的路由
                "--subnet", str(subnet),
                "-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated",  # 宿主机在这个网络里没有 IP
                "--label", f"{self.prefix}.managed=1",
                "--label", f"{self.prefix}.task_id={task_id}",
                "--label", f"{self.prefix}.attempt={attempt}",
                name, timeout=30,
            )  # fmt: skip
            if code == 0:
                break
            # 失败多半是子网和已有网络重叠，换一个再试。别的原因（dockerd 挂了）会每次都失败，试完为止
        else:
            raise SandboxNetworkError(f"建不起沙箱网络（试了 {NETWORK_CREATE_TRIES} 个子网）")
        code, _ = await _run_quiet(
            self.docker, "network", "connect", "--alias", PROXY_ALIAS, name, self.proxy_container, timeout=30
        )
        if code != 0:
            await self._remove_network(name)
            raise SandboxNetworkError(f"代理容器 {self.proxy_container} 接不进沙箱网络（不存在或没在运行）")

    async def _remove_network(self, name: str) -> bool:
        """先把代理断开再删：网络上还有成员时 docker network rm 会失败。两步都幂等。"""
        if self.proxy_container is not None:
            await _run_quiet(self.docker, "network", "disconnect", "-f", name, self.proxy_container, timeout=30)
        code, _ = await _run_quiet(self.docker, "network", "rm", "-f", name, timeout=30)
        return code == 0

    async def sweep_networks(self, min_age: float = 600) -> int:
        """删掉残留的沙箱网络：worker 被 kill -9 时没走到 stop，网络就留下了。返回删了几个。

        只删"建了超过 min_age 秒，而且除了代理没有别的成员"的。不看年龄的话，
        别的 worker 刚建好网络、容器还没启动的那一刻会被误删，那次运行就连不上代理了。
        正在跑的长任务网络上有沙箱容器，不会被删。
        """
        code, out = await _run_quiet(
            self.docker, "network", "ls", "-q", "--filter", f"label={self.prefix}.managed=1", timeout=15
        )
        ids = out.decode().split() if code == 0 else []
        if not ids:
            return 0
        code, out = await _run_quiet(self.docker, "network", "inspect", *ids, timeout=30)
        if code != 0:
            return 0  # 列出来到 inspect 之间被删了一个，整条命令就失败；下一轮再来
        now = datetime.now(UTC)
        removed = 0
        for net in json.loads(out):
            members = [c.get("Name") for c in (net.get("Containers") or {}).values()]
            if any(m != self.proxy_container for m in members):
                continue
            created = _parse_docker_time(net.get("Created", ""))
            if created is None or (now - created).total_seconds() < min_age:
                continue
            if await self._remove_network(net["Name"]):
                removed += 1
        if removed:
            logger.info("removed %d leftover sandbox networks", removed)
        return removed


def _parse_docker_time(value: str) -> datetime | None:
    """Docker 的时间带纳秒（9 位小数），fromisoformat 只认到微秒，先截到 6 位。"""
    m = re.fullmatch(r"(.+?T\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)", value)
    if not m:
        return None
    frac = f".{m[2][:6]}" if m[2] else ""
    tz = "+00:00" if m[3] == "Z" else m[3]
    with contextlib.suppress(ValueError):
        return datetime.fromisoformat(m[1] + frac + tz)
    return None


class _DockerRun(SandboxRun):
    # 取消时最多重试几轮 docker stop：覆盖"CLI 已启动但容器还没创建出来"的窗口
    STOP_ROUNDS = 5

    def __init__(self, box: DockerSandbox, task_id: uuid.UUID, attempt: int, workspace: Path, *, egress: bool) -> None:
        self.box = box
        self.egress = egress
        self.network_created = False
        self.task_id = task_id
        self.attempt = attempt
        self.workspace = workspace
        self.name = f"{box.prefix}-{task_id}-{attempt}"  # 确定性名字：worker 不需要记住容器 ID 也能找到它
        self.oom_killed = False
        self.stopped_by_us = False

    def docker_args(self, argv: list[str], env: dict[str, str], secret_keys: tuple[str, ...]) -> list[str]:
        """拼 docker run 的完整 argv。唯一生成 --mount 的地方。"""
        b = self.box
        args = [
            b.docker, "run",
            "-i",                                   # 不加 -i，容器的 stdin 是空的，prompt 送不进去
            "--name", self.name,
            "--label", f"{b.prefix}.managed=1",     # reconcile 循环按 label 找孤儿容器（S2-D6）
            "--label", f"{b.prefix}.task_id={self.task_id}",
            "--label", f"{b.prefix}.attempt={self.attempt}",
            "--init",                               # PID 1 是 tini：转发信号、回收僵尸；Rove 不是 PID 1
            "--user", b.user,
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",  # setuid 程序不再提权
            "--read-only",                          # 根文件系统只读：没有可写层，写不爆宿主机磁盘
            "--tmpfs", f"/tmp:rw,nosuid,nodev,size={b.tmpfs_size}",
            "--cpus", str(b.cpus),
            "--memory", b.memory,
            "--memory-swap", b.memory,              # 等于 --memory：不许拿 swap 续命
            "--pids-limit", str(b.pids_limit),      # fork bomb 上限
            "--mount", f"type=bind,src={self.workspace},dst={CONTAINER_WORKSPACE}",
            "--workdir", CONTAINER_WORKSPACE,
            "--env", f"HOME={CONTAINER_HOME}",
            # venv 还没建（第一次运行、或建失败）时 PATH 里这一项不存在，不影响别的命令
            "--env", f"PATH={CONTAINER_VENV}/bin:{IMAGE_PATH}",
            "--env", f"VIRTUAL_ENV={CONTAINER_VENV}",
            # 网络和容器同名：一次 attempt 一个，名字确定，stop 和孤儿清理都能按名字找到
            "--network", self.name if self.egress else "none",
        ]  # fmt: skip
        for key, value in env.items():
            # 密钥只写变量名：docker CLI 从它自己的环境里取值，argv（ps 人人可见）里没有值
            args += ["--env", key if key in secret_keys else f"{key}={value}"]
        return [*args, b.image, *argv]

    async def start(self, argv, *, env, secret_keys, stderr):
        args = self.docker_args(argv, env, secret_keys)
        if self.egress:
            await self.box._create_network(self.name, self.task_id, self.attempt)
            self.network_created = True
        try:
            return await self._spawn(args, env, secret_keys, stderr)
        except BaseException:
            # start 抛异常时调用方拿不到 proc，也就不会调 stop：网络要在这里删
            if self.network_created:
                await self.box._remove_network(self.name)
            raise

    async def _spawn(self, args, env, secret_keys, stderr):
        # docker CLI 是 worker 自己的工具，需要 worker 的 HOME（~/.docker 里的 context）等；
        # 进容器的只有 --env 列出的名字，所以这里给它完整环境不会漏给 Agent
        cli_env = {**os.environ, **{k: env[k] for k in secret_keys if k in env}}
        return await asyncio.create_subprocess_exec(
            *args,
            env=cli_env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr,
            limit=LINE_LIMIT,
        )

    async def stop(self, proc, grace):
        """stop → 等 CLI 退出 → inspect 取证 → rm。

        docker stop -t grace：SIGTERM 给 PID 1（tini 转发给 Rove），grace 秒后 SIGKILL。
        容器 PID 1 退出时内核杀掉命名空间里所有进程，Rove 起的后台工具不会成为孤儿。
        """
        docker = self.box.docker
        for _ in range(self.STOP_ROUNDS):
            if proc.returncode is not None:
                break
            self.stopped_by_us = True
            await _run_quiet(docker, "stop", "-t", str(math.ceil(max(grace, 0))), self.name, timeout=grace + 15)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), 2)
        if proc.returncode is None:
            # dockerd 卡住之类的异常情况：放弃 CLI，后面 rm -f 兜底；仍漏掉的交给 reconcile 循环
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()

        # container inspect 而不是 inspect：网络和容器同名，通用的 inspect 两个都会匹配
        code, out = await _run_quiet(docker, "container", "inspect", "--format", "{{json .State}}", self.name, timeout=15)
        if code == 0:
            with contextlib.suppress(ValueError):
                self.oom_killed = bool(json.loads(out).get("OOMKilled"))
        # 容器此时已停止，-f 只为兜底（比如上面放弃了 CLI，容器还在跑）
        await _run_quiet(docker, "rm", "-f", self.name, timeout=30)
        if self.network_created:
            await self.box._remove_network(self.name)  # 删不掉的留给 sweep_networks

    def exit_info(self, returncode):
        base = dict(oom_killed=self.oom_killed, stopped_by_us=self.stopped_by_us)
        if returncode in DOCKER_EXIT_CAUSES and not self.stopped_by_us:
            return ExitInfo(returncode, docker_error=True, **base,
                            cause=f"{DOCKER_EXIT_CAUSES[returncode]}（exit {returncode}）")
        sig = None
        if returncode > 128:
            sig = _signal_name(returncode - 128)  # 容器里的信号死亡表现为 128+N
            cause = f"killed by {sig}"
        elif returncode < 0:
            sig = _signal_name(-returncode)
            cause = f"docker CLI killed by {sig}"
        else:
            cause = f"exited with code {returncode}"

        # OOMKilled 是粘性标记，只有"死于 SIGKILL 且不是我们杀的"时它才可能是死因：
        # OOM killer 发的是 SIGKILL，死于 SIGTERM（143）或正常退出的 Agent 不可能是被 OOM 杀的。
        # 137 + OOMKilled 仍有歧义（也可能是外部 SIGKILL），取最可能的解释，证据留在 facts 里
        oom_is_cause = self.oom_killed and returncode == 128 + signal.SIGKILL and not self.stopped_by_us
        if oom_is_cause:
            cause = f"内存超过上限 {self.box.memory}，被 OOM killer 杀死（exit {returncode}）"
        elif self.oom_killed:
            cause += "（期间有进程被 OOM killer 杀死）"
        return ExitInfo(returncode, signal=sig, oom_is_cause=oom_is_cause, **base, cause=cause)
