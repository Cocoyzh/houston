"""worker 侧拉取仓库（S2-D5）：按 API 钉住的 commit_sha 把代码放进工作区。

    git init → fetch --depth=1 <sha>（暂时性失败退避重试）→ cat-file 确认是 commit
    → ls-tree 边读边数，超限就停（防 git bomb）→ checkout

API 层只问过服务器"ref 指向哪个 SHA"，没见过对象本身；这里第一次真正拿到对象，所以由这里核实：
- 类型：ls-remote 不带对象类型，而按 tree 的 SHA 也能 fetch 成功（实测），所以必须 cat-file 看一眼。
- 大小：git 按内容去重，几 KB 的仓库能展开成上百万个文件（实测 8 个对象、1,000,000 个路径）。
  fetch 只把压缩后的对象写进 .git，checkout 才把文件展开到磁盘，所以在 checkout 之前用 ls-tree 数。
  ls-tree 本身也会被炸：必须边读边数，到上限立刻杀掉，不能先把输出全部读进内存。

安全上沿用 app.services.git 的做法：参数列表 exec 不经过 shell、隔离 env 和配置、
只放行指定协议、超时或取消时整组杀进程。另外：
- transfer.fsckObjects：拉取时校验对象格式，拒绝路径里带 .. 或 .git 之类的畸形 tree。
- 新建的 .git 由我们 init，仓库内容改不了它的 config 和 hooks；
  拉下来的 .gitattributes 想指定 filter 也没用：filter 驱动只能在 config 里定义，而 config 是隔离的。

已知限制：没有磁盘配额，fetch 阶段下载的包只受超时限制（下载完才轮到 ls-tree 去数）；子模块不拉取；
macOS 上大小写 / Unicode 等价路径的碰撞没有验证过。
"""

import asyncio
import logging
import os
import random
import shutil
import signal
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from app.services.git import PERMANENT_128, git_env

logger = logging.getLogger(__name__)

FETCH_TIMEOUT = 120.0  # 单次 fetch；走代理时 GitHub 往返就要几秒
LOCAL_TIMEOUT = 60.0  # 只读本地对象的命令（cat-file、ls-tree、checkout）
DRAIN_TIMEOUT = 10.0  # 杀进程之后把管道读空的时限
FETCH_ATTEMPTS = 3
BACKOFF_BASE = 1.0  # 第 n 次重试前等 BACKOFF_BASE * 2**n 秒，再乘 0.5–1 的随机系数
MAX_FILES = 20_000
MAX_TOTAL_BYTES = 200 << 20  # 所有 blob 的总大小（转换已关掉，见 _NO_CONVERSION，写盘大小就是这个）
STDOUT_CAP = 64 << 10  # 本地命令的输出都很短；超出的部分丢弃
STDERR_TAIL = 4 << 10  # 错误信息只留最后 4 KiB：恶意服务器可以通过 sideband 往 stderr 一直灌

# fetch 退出码 128 时，这些文字说明重试没有用：
# not our ref = 服务器上没有这个对象（被 force push 掉了）；transport ... not allowed = 协议被我们禁了
_FETCH_PERMANENT = (*PERMANENT_128, "not our ref", "not allowed")

# 写进 .git/info/attributes（优先级高于仓库里的 .gitattributes），关掉 checkout 时的所有内容转换。
# 否则仓库可以让文件在写盘时变大，绕过按 blob 大小算的 MAX_TOTAL_BYTES：
# 实测 11 字节的 blob 配上 working-tree-encoding=UTF-32LE + ident + eol=crlf，写出来 220 字节
_NO_CONVERSION = "* -text -crlf -eol -ident -filter -working-tree-encoding\n"


class CheckoutError(Exception):
    """拉取失败的基类。"""


class CheckoutRejected(CheckoutError):
    """永久失败：对象不存在、不是 commit、超出大小限制。重试没有用。"""


class CheckoutUnavailable(CheckoutError):
    """暂时性失败（超时、网络），已经按退避重试过仍然失败。"""


@dataclass
class CheckoutStats:
    files: int
    total_bytes: int
    fetch_attempts: int


class _Timeout(Exception):
    pass


def _git_args(protocols: Sequence[str]) -> list[str]:
    args = ["git", "-c", "protocol.allow=never"]
    for p in protocols:
        args += ["-c", f"protocol.{p}.allow=always"]
    return args


async def _start(workspace: Path, args: list[str], *, stderr=asyncio.subprocess.PIPE):
    try:
        return await asyncio.create_subprocess_exec(
            *args,
            cwd=workspace,
            # GIT_ATTR_NOSYSTEM：连宿主机的 /etc/gitattributes 也不读（GIT_CONFIG_NOSYSTEM 管不到它）
            env={**git_env(), "GIT_ATTR_NOSYSTEM": "1"},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr,
            start_new_session=True,  # 自成进程组：fetch 真正联网的是子进程 git-remote-https
        )
    except OSError as e:
        raise CheckoutError(f"failed to start git: {e}") from None


async def _collect(stream: asyncio.StreamReader | None, cap: int, *, tail: bool) -> bytes:
    """读到 EOF，但内存里最多留 cap 字节（tail=True 留最后的，否则留开头的）。"""
    buf = bytearray()
    if stream is None:
        return b""
    while chunk := await stream.read(65536):
        buf += chunk
        if len(buf) > cap:
            if tail:
                del buf[: len(buf) - cap]
            else:
                del buf[cap:]
    return bytes(buf)


async def _cleanup(proc: asyncio.subprocess.Process, *, group: bool) -> None:
    """中止一个还没读完的进程：杀掉 → 把管道读空 → 回收。

    必须读空：asyncio 的 wait() 要等所有管道断开才返回，而我们停止读取后缓冲区一旦超过
    2 × limit（128 KiB），asyncio 会暂停读取，管道就永远看不到 EOF——不读空，wait() 会永远等下去
    （实测：边读边数的 ls-tree 在上限处中止后卡住）。

    什么时候 killpg：
    - proc.returncode is None：组长还没被回收，组号不会被分给别人，可以放心杀。
    - group=True（fetch）：git 自己退出了，它的子进程 git-remote-https 可能还拿着管道；
      管道没断说明组里还有进程，组号同样不会被复用（见 app.services.git）。
    - 其余情况（本地命令已被回收）：没有子进程要清理，也不该对一个可能已被复用的组号发信号。
    """
    if proc.returncode is None or group:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            # 组里没有活进程了。macOS 上组里只剩僵尸（已退出、未回收）时报的是 EPERM 而不是 ESRCH（实测）
            pass

    async def drain() -> None:
        await asyncio.gather(_collect(proc.stdout, 0, tail=True), _collect(proc.stderr, 0, tail=True))
        await proc.wait()

    try:
        await asyncio.wait_for(drain(), DRAIN_TIMEOUT)
    except TimeoutError:
        # 只可能是组外的进程还拿着管道（比如它自己 setsid 了）。不再等，记下来
        logger.error("git pid=%s: pipes still open %.0fs after kill", proc.pid, DRAIN_TIMEOUT)


async def _run(workspace: Path, args: list[str], timeout: float, *, group: bool = False) -> tuple[int, str, str]:
    """跑一个命令，stdout 留开头 STDOUT_CAP 字节，stderr 留最后 STDERR_TAIL 字节。"""
    proc = await _start(workspace, args)

    async def go() -> tuple[int, bytes, bytes]:
        out, err = await asyncio.gather(
            _collect(proc.stdout, STDOUT_CAP, tail=False), _collect(proc.stderr, STDERR_TAIL, tail=True)
        )
        return await proc.wait(), out, err

    try:
        try:
            rc, out, err = await asyncio.wait_for(go(), timeout)
        except BaseException:
            await _cleanup(proc, group=group)
            raise
    except TimeoutError:
        raise _Timeout from None
    return rc, out.decode(errors="replace"), err.decode(errors="replace")


async def _fresh_repo(workspace: Path, sha: str) -> None:
    """（重新）建一个空仓库。每次 fetch 都从这里开始。

    - 重建而不是复用：fetch 被 SIGKILL 时来不及删 .git/shallow.lock，复用的话之后每次重试都报
      "shallow.lock: File exists"（实测），网络恢复了也拉不下来。
    - --template= 不用宿主机的模板目录（里面可能有 hooks）。
    - --object-format：64 位 SHA 是 SHA-256 仓库，SHA-1 仓库拉不了它。
    """
    # 同步删大目录会占住事件循环，心跳跟着停（S4-D1）：放进线程池
    await asyncio.to_thread(shutil.rmtree, workspace / ".git", ignore_errors=True)
    fmt = "sha256" if len(sha) == 64 else "sha1"
    await _local(workspace, "init", "--quiet", "--template=", f"--object-format={fmt}")
    info = workspace / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text(_NO_CONVERSION)


async def _fetch_once(workspace: Path, repo_url: str, sha: str, protocols: Sequence[str], timeout: float):
    """一次 fetch。暂时性失败抛 CheckoutUnavailable，永久失败抛 CheckoutRejected。"""
    args = [
        *_git_args(protocols),
        "-c", "transfer.fsckObjects=true",
        "fetch", "--quiet", "--depth=1", "--no-tags", "--", repo_url, sha,
    ]  # fmt: skip
    try:
        rc, _, err = await _run(workspace, args, timeout, group=True)
    except _Timeout:
        raise CheckoutUnavailable(f"git fetch timed out after {timeout:.0f}s") from None
    if rc == 0:
        return
    msg = err.strip()
    if rc == 128 and any(s in msg.lower() for s in _FETCH_PERMANENT):
        raise CheckoutRejected(f"git fetch rejected: {msg[-300:]}")
    # 无法归类的按暂时性处理，和 API 层同样的理由：误判成暂时的只是多重试几次
    raise CheckoutUnavailable(f"git fetch failed (exit {rc}): {msg[-300:]}")


async def _fetch(workspace, repo_url, sha, protocols, timeout, attempts) -> int:
    """带退避重试的 fetch，返回用了几次。只重试暂时性失败，每次都在新建的空仓库里拉。"""
    for i in range(attempts):
        await _fresh_repo(workspace, sha)
        try:
            await _fetch_once(workspace, repo_url, sha, protocols, timeout)
            return i + 1
        except CheckoutUnavailable as e:
            if i == attempts - 1:
                raise
            # 指数退避 + 随机抖动：大量 worker 同时失败时不在同一时刻一起重试
            delay = BACKOFF_BASE * 2**i * random.uniform(0.5, 1)
            logger.warning("fetch attempt %d/%d failed, retry in %.1fs: %s", i + 1, attempts, delay, e)
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")


async def _count_tree(workspace: Path, sha: str, max_files: int, max_bytes: int) -> tuple[int, int]:
    """边读 ls-tree 边数，超限立刻停。返回 (文件数, 总字节数)。"""
    # stderr 不接管道：边读 stdout 的时候没人读它，写满了 ls-tree 会卡住
    proc = await _start(workspace, ["git", "ls-tree", "-r", "-l", sha], stderr=asyncio.subprocess.DEVNULL)
    files = total = 0

    async def consume() -> int:
        nonlocal files, total
        assert proc.stdout is not None
        # 每行一个条目：<mode> <type> <object> <size>\t<path>；路径里的特殊字符会被 git 加引号转义，不会跨行
        while line := await proc.stdout.readline():
            meta, _, _path = line.partition(b"\t")
            parts = meta.split()
            files += 1
            if len(parts) == 4 and parts[3] != b"-":  # 子模块（gitlink）的大小是 "-"
                total += int(parts[3])
            if files > max_files:
                raise CheckoutRejected(f"repository has more than {max_files} files")
            if total > max_bytes:
                raise CheckoutRejected(f"repository is larger than {max_bytes} bytes")
        return await proc.wait()

    try:
        try:
            rc = await asyncio.wait_for(consume(), LOCAL_TIMEOUT)
        except BaseException:
            await _cleanup(proc, group=False)
            raise
    except TimeoutError:
        raise CheckoutRejected(f"git ls-tree did not finish in {LOCAL_TIMEOUT:.0f}s") from None
    except ValueError:  # 单行超过 StreamReader 上限（64 KiB）：路径长得不正常
        raise CheckoutRejected("repository contains an absurdly long path") from None
    if rc != 0:
        raise CheckoutError(f"git ls-tree failed (exit {rc})")
    return files, total


async def _local(workspace: Path, *args: str) -> str:
    try:
        rc, out, err = await _run(workspace, ["git", *args], LOCAL_TIMEOUT)
    except _Timeout:
        raise CheckoutError(f"git {args[0]} timed out") from None
    if rc != 0:
        raise CheckoutError(f"git {args[0]} failed: {err.strip()[-300:]}")
    return out.strip()


async def checkout(
    workspace: Path,
    repo_url: str,
    sha: str,
    *,
    protocols: Sequence[str] = ("https",),
    max_files: int = MAX_FILES,
    max_bytes: int = MAX_TOTAL_BYTES,
    fetch_timeout: float = FETCH_TIMEOUT,
    fetch_attempts: int = FETCH_ATTEMPTS,
) -> CheckoutStats:
    """把 repo_url 的 sha 检出到 workspace（必须是空目录）。

    protocols 只能由代码传入，不来自任何用户输入或配置：生产用默认值（只有 https），
    测试显式传 ("file",) 去拉本地仓库。
    """
    if any(workspace.iterdir()):
        raise CheckoutError(f"workspace is not empty: {workspace}")
    attempts = await _fetch(workspace, repo_url, sha, protocols, fetch_timeout, fetch_attempts)
    kind = await _local(workspace, "cat-file", "-t", sha)
    if kind != "commit":
        raise CheckoutRejected(f"{sha} is a {kind}, not a commit")
    files, total = await _count_tree(workspace, sha, max_files, max_bytes)
    await _local(workspace, "checkout", "--quiet", "--detach", sha)
    return CheckoutStats(files=files, total_bytes=total, fetch_attempts=attempts)
