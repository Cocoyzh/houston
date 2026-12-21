"""检查点的文件层（S4-D3）：从工作区安全地读 Rove 写的检查点，重派时恢复工作区、写 resume 文件。

信任边界：工作区里的一切都是 Agent 能改的。Rove 的 bash 工具可以把 .rove 或 checkpoints
换成指向任意位置的软链接，worker 按路径去读，就会替 Agent 读出它自己读不到的文件
（比如 worker 的 .env），再存进数据库、写进下一次的 resume 文件交给 Agent——confused deputy。

所以这里不按路径打开，而是逐级打开：先拿到工作区目录的 fd，再用 dir_fd 一级一级往下开，
每一级都带 O_NOFOLLOW。O_NOFOLLOW 只管路径的最后一段，单用一次挡不住中间某一级是软链接
（open(".rove/checkpoints/x", O_NOFOLLOW) 照样穿过 .rove 这个链接）；逐级打开后每一级都是"最后一段"。
打开之后的检查（是不是普通文件、多大）都对 fd 做（fstat），不再回头看路径：
检查和使用是同一个对象，Agent 在中间把文件换掉也没用（TOCTOU）。

这些函数都是同步阻塞的，调用方放进 asyncio.to_thread，不卡住事件循环（心跳在同一个循环上）。
"""

import hashlib
import json
import os
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

from app.services.artifacts import baseline_dir

CHECKPOINT_DIR = (".rove", "checkpoints")
RESUME_DIR = ".rove"
RESUME_NAME = "resume.json"
RESUME_ARG = f"{RESUME_DIR}/{RESUME_NAME}"  # 相对工作区，Rove 按 ROVE_WORKSPACE（= cwd）解析
MAX_CHECKPOINT_BYTES = 10 << 20

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class CheckpointRejected(Exception):
    """这份检查点不存：路径不对、是软链接、不是普通文件、太大、校验和不符、内容对不上。"""


@dataclass(frozen=True)
class VerifiedCheckpoint:
    data: bytes
    sha256: str


def checkpoint_name(seq: int) -> str:
    return f"ckpt-{seq:06d}.json"  # 和 Rove 的 CheckpointWriter 一致


def read_checkpoint(workspace: Path, *, seq: int, step: int, sha256: str, max_bytes: int = MAX_CHECKPOINT_BYTES
                    ) -> VerifiedCheckpoint:
    """读 Rove 刚写好的第 seq 份检查点，校验通过才返回。

    文件名由 seq 算出来，不用事件里的 file 字段：路径不交给 Rove（更不交给 Agent）决定。
    """
    if not isinstance(seq, int) or not isinstance(step, int) or seq < 1 or step < 0:
        raise CheckpointRejected(f"seq/step 不合法：{seq!r}/{step!r}")
    data = _read_regular_file(workspace, [*CHECKPOINT_DIR, checkpoint_name(seq)], max_bytes)
    actual = hashlib.sha256(data).hexdigest()
    if actual != sha256:
        raise CheckpointRejected(f"sha256 不符：事件说 {str(sha256)[:12]}…，文件是 {actual[:12]}…")
    # 存之前确认它能被下一次恢复用上：坏的存进去，重派后 Rove 读档失败，任务以 config_error 结束
    try:
        doc = json.loads(data)
    except ValueError as e:
        raise CheckpointRejected(f"不是合法 JSON：{e}") from e
    if not isinstance(doc, dict) or doc.get("seq") != seq or doc.get("step") != step:
        raise CheckpointRejected("文件里的 seq/step 和事件不一致")
    return VerifiedCheckpoint(data=data, sha256=actual)


def _read_regular_file(workspace: Path, parts: list[str], max_bytes: int) -> bytes:
    fds: list[int] = []
    try:
        # 工作区目录本身是 worker 建的（workspace_root/<task>/<attempt>），从它开始逐级往下
        fds.append(os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC))
        for name in parts[:-1]:
            fds.append(os.open(name, _DIR_FLAGS, dir_fd=fds[-1]))   # 这一级是软链接 → ELOOP
        # O_NONBLOCK：如果是 FIFO，open 不会卡住等写端（下面的 S_ISREG 会拒绝它）
        fds.append(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fds[-1]))
        st = os.fstat(fds[-1])
        if not stat.S_ISREG(st.st_mode):
            raise CheckpointRejected(f"{'/'.join(parts)} 不是普通文件")
        if st.st_size > max_bytes:
            raise CheckpointRejected(f"{st.st_size} 字节，超过上限 {max_bytes}")
        with os.fdopen(fds.pop(), "rb") as f:   # fdopen 接管这个 fd，with 结束时关闭
            data = f.read(max_bytes + 1)        # 多读一个字节：fstat 之后文件还在长也能发现
        if len(data) > max_bytes:
            raise CheckpointRejected(f"超过上限 {max_bytes} 字节")
        return data
    except OSError as e:
        raise CheckpointRejected(f"打不开 {'/'.join(parts)}：{e.strerror or e}") from e
    finally:
        for fd in fds:
            os.close(fd)


def restore_workspace(prev: Path, workspace: Path) -> bool:
    """把上一个 attempt 的工作区和它的基线仓库（<attempt>.git）拷成本次的。拷不成返回 False，不留半截。

    基线一起拷：patch 要相对"原始仓库代码"算，Agent 之前做的改动也算这次任务的产出。
    symlinks=True：工作区里的软链接原样拷成软链接，不跟着它去拷指向的内容
    （跟着拷就又是 confused deputy：Agent 放一个指向 /etc 的链接，worker 把它拷进来）。
    """
    pairs = [(prev, workspace), (baseline_dir(prev), baseline_dir(workspace))]
    # 两个都得是真目录：上一个 attempt 的目录是 worker 建的，不该是软链接；在别的机器上跑的就不存在
    if not all(src.is_dir() and not src.is_symlink() for src, _ in pairs):
        return False
    try:
        for src, dst in pairs:
            _remove(dst)  # 同一 attempt 的残留（worker 在这一步崩溃后重跑）
            shutil.copytree(src, dst, symlinks=True, ignore=_skip_special_files)
        return True
    except (OSError, shutil.Error):
        for _, dst in pairs:
            _remove(dst)
        return False


_ATTEMPT_DIR = re.compile(r"(\d+)(\.git)?")
_TURN_BASELINE = re.compile(r"turn-(\d+)\.git(\.tmp)?")


def prune_workspaces(task_dir: Path, *, current: int, keep: int | None, turn: int) -> list[str]:
    """删掉这个任务用不到了的工作区和基线，返回删掉的名字（P0.5）。

    多轮对话让任务活得很久，每个 attempt 一份工作区（拷来的，含 .houston-env）不删的话会一直堆。
    还要用的只有三样，其余都删：
      - 当前 attempt 的（current）
      - 最新检查点所在 attempt 的（keep）：当前 attempt 一份检查点都没写就挂了的话，下一个 attempt 还要从它拷。
        所以是拷不是改名：改名之后这一份就没了
      - 这一轮的基线 turn-<turn>.git：这一轮后面的 attempt 还要用
    产物（<n>.artifacts）和 stderr 日志都留着：很小，下载历史轮次的产物要用。
    调用方必须先确认更早的 attempt 都停了（stop_previous_attempts），否则可能删掉一个还在被写的目录。
    任务目录里的东西都是 worker 建的（Agent 只能写 <attempt>/ 里面），名字可信。
    """
    removed = []
    for entry in sorted(task_dir.iterdir()):
        if m := _ATTEMPT_DIR.fullmatch(entry.name):
            stale = int(m[1]) < current and int(m[1]) != keep
        elif m := _TURN_BASELINE.fullmatch(entry.name):
            stale = int(m[1]) < turn
        else:
            continue
        if stale:
            _remove(entry)
            removed.append(entry.name)
    return removed


def _skip_special_files(directory: str, names: list[str]) -> set[str]:
    """FIFO、socket、设备文件不拷：copy2 遇到 FIFO 会报错，打开设备文件可能卡住或读出不该读的东西。"""
    skipped = set()
    for name in names:
        mode = os.lstat(os.path.join(directory, name)).st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
            skipped.add(name)
    return skipped


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def write_resume_file(workspace: Path, content: bytes) -> None:
    """写 <workspace>/.rove/resume.json。拷过来的工作区里 .rove 或 resume.json 可能是 Agent 放的软链接，
    按路径写就是替 Agent 往任意位置写文件，所以和读一样逐级用 dir_fd：
    .rove 不是真目录就删掉重建，resume.json 先删再用 O_EXCL 新建（O_EXCL + O_CREAT 不跟随软链接）。
    """
    ws_fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        try:
            st = os.lstat(RESUME_DIR, dir_fd=ws_fd)
            if not stat.S_ISDIR(st.st_mode):
                os.unlink(RESUME_DIR, dir_fd=ws_fd)   # 软链接或普通文件：unlink 删的是它本身，不碰指向的东西
                raise FileNotFoundError
        except FileNotFoundError:
            os.mkdir(RESUME_DIR, 0o755, dir_fd=ws_fd)
        dir_fd = os.open(RESUME_DIR, _DIR_FLAGS, dir_fd=ws_fd)
        try:
            try:
                os.unlink(RESUME_NAME, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            fd = os.open(RESUME_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o644, dir_fd=dir_fd)
            with os.fdopen(fd, "wb") as f:
                f.write(content)
        finally:
            os.close(dir_fd)
    finally:
        os.close(ws_fd)
