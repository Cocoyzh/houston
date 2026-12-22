"""产物生成（S2-D4）：基线快照与 patch。

工作区里的一切都由 Agent 控制，包括它的 .git，所以：

- 基线由 worker 在 Rove 启动前拍下，存进挂载范围外的私有 bare 仓库（布局见 app.services.artifacts）。
  patch 相对它计算：Agent 自己 commit、reset、甚至 rm -rf .git 都改变不了基线。
- git 只用这个私有仓库（--git-dir），工作区里叫 .git 的目录一律跳过：
  Agent 写进自己 .git/config 的 fsmonitor、diff.external 之类的命令，worker 根本读不到。
- add --force：不听工作区的 .gitignore，否则 Agent 写一行就能把文件从 patch 里藏起来。
- 临时 index（GIT_INDEX_FILE）放在私有仓库里，不碰工作区。
"""

import asyncio
import os
import shutil
from pathlib import Path

from app.services.artifacts import ENV_DIR, baseline_dir

GIT_TIMEOUT = 120.0
# 不算 Agent 改动的东西：
# - 解释器和测试工具写在源码旁边的缓存（任意深度）
# - Rove 自己的状态目录，只在工作区根（见 rove/paths.py：任务清单、草稿脚本、TMPDIR、记忆、transcript）。
#   代价：仓库里本来就有同名目录时，Agent 对它的修改不会出现在 patch 里（基线也同样不含它，两边一致）
# - Agent 装的依赖（.houston-env，P0.5），同样只在工作区根
EXCLUDES = (
    ":(exclude,glob)**/__pycache__/**",
    ":(exclude,glob)**/.pytest_cache/**",
    ":(exclude,glob).rove/**",
    ":(exclude,glob).tasks/**",
    ":(exclude,glob).team/**",
    f":(exclude,glob){ENV_DIR}/**",
)


class ArtifactError(Exception):
    pass


async def _git(workspace: Path, *args: str, bare_init: bool = False, git_dir: Path | None = None) -> None:
    git_dir = git_dir or baseline_dir(workspace)
    location = [] if bare_init else [f"--git-dir={git_dir}", f"--work-tree={workspace}"]
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        # 不读宿主机的系统级、用户级配置：比如你开了 commit 签名，基线提交会卡住
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_INDEX_FILE": str(git_dir / "houston.index"),
    }
    proc = await asyncio.create_subprocess_exec(
        "git", *location,
        "-c", "user.name=houston-worker", "-c", "user.email=worker@houston.invalid",
        "-c", "safe.directory=*",  # 容器写的文件属主可能不是 worker；仓库是私有的，配置只有我们自己写
        *args,
        env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    try:
        _, err = await asyncio.wait_for(proc.communicate(), GIT_TIMEOUT)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise ArtifactError(f"git {args[0]} 超时") from None
    if proc.returncode != 0:
        raise ArtifactError(f"git {args[0]} 失败：{err.decode(errors='replace')[-500:]}")


# EXCLUDES 去掉 :(exclude,glob) 前缀，供 git rm --cached 从检出基线里剔除仓库自带的排除路径
_EXCLUDE_SPECS = tuple(p.replace(":(exclude,glob)", ":(glob)", 1) for p in EXCLUDES)


async def snapshot_baseline(workspace: Path, git_dir: Path | None = None) -> None:
    """Agent 启动前调用：把工作区当前内容提交进私有仓库（默认是本 attempt 的 <attempt>.git）。工作区为空时基线是空树。"""
    git_dir = git_dir or baseline_dir(workspace)
    # 同一 attempt 的残留（worker 崩溃后重跑）：重新拍。放进线程池，不占住事件循环饿死心跳（S4-D1）
    await asyncio.to_thread(shutil.rmtree, git_dir, ignore_errors=True)
    await _git(workspace, "init", "--quiet", "--bare", str(git_dir), bare_init=True, git_dir=git_dir)
    await _git(workspace, "add", "--all", "--force", "--", ".", *EXCLUDES, git_dir=git_dir)
    await _git(workspace, "commit", "--quiet", "--allow-empty", "-m", "houston baseline", git_dir=git_dir)


async def snapshot_baseline_from_checkout(workspace: Path, commit_sha: str, git_dir: Path | None = None) -> None:
    """刚完成 repo.checkout 后的快速基线（仅在 Agent 从未启动过时调用）：

    直接把刚刚由 worker 自己拉进 workspace/.git/objects 的 pack 独立拷贝进私有 bare 仓库
    （不建硬链接、不拷 config/hooks），跳过对上万文件重新哈希压缩写松散对象的 10+ 秒开销。
    """
    git_dir = git_dir or baseline_dir(workspace)
    fmt = "sha256" if len(commit_sha) == 64 else "sha1"
    await asyncio.to_thread(shutil.rmtree, git_dir, ignore_errors=True)
    await _git(
        workspace, "init", "--quiet", "--bare", f"--object-format={fmt}", str(git_dir),
        bare_init=True, git_dir=git_dir,
    )
    src_objects = workspace / ".git" / "objects"
    dst_objects = git_dir / "objects"

    def _copy_objects() -> None:
        shutil.rmtree(dst_objects, ignore_errors=True)
        shutil.copytree(src_objects, dst_objects, symlinks=False)

    await asyncio.to_thread(_copy_objects)
    await _git(workspace, "update-ref", "HEAD", commit_sha, git_dir=git_dir)
    await _git(workspace, "read-tree", "HEAD", git_dir=git_dir)
    # 如果上游仓库本身提交了 EXCLUDES 里的路径（如 __pycache__），从基线 index 移除后再建一次基线 commit
    await _git(workspace, "rm", "--cached", "-r", "--quiet", "--ignore-unmatch", "--", *_EXCLUDE_SPECS, git_dir=git_dir)
    # 若 rm 未改动 index（绝大多数仓库），HEAD 本身就是干净基线；否则提交剔除后的树
    proc = await asyncio.create_subprocess_exec(
        "git", f"--git-dir={git_dir}", "diff", "--cached", "--quiet", "HEAD",
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_INDEX_FILE": str(git_dir / "houston.index"),
        },
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    if await proc.wait() != 0:
        await _git(workspace, "commit", "--quiet", "--allow-empty", "-m", "houston baseline", git_dir=git_dir)


TURN_BASELINE_READY = "houston-ready"


async def ensure_turn_baseline(workspace: Path, git_dir: Path) -> bool:
    """这一轮的基线（P0.5）：只在这一轮第一次拍，之后同一轮的 attempt 都沿用。返回是否新拍了一份。

    为什么不能每个 attempt 重拍：这一轮的 attempt 1 写了检查点后挂了，attempt 2 拷来的工作区里
    已经有这一轮的改动，重拍的话 turn_patch 就漏掉它们。
    拍到一半挂了：先拍在临时目录，拍完写标记再改名，残留的临时目录下次重来，不会被当成拍好的基线。
    """
    if (git_dir / TURN_BASELINE_READY).is_file():
        return False
    tmp = git_dir.with_name(git_dir.name + ".tmp")
    await snapshot_baseline(workspace, tmp)
    (tmp / TURN_BASELINE_READY).touch()
    await asyncio.to_thread(shutil.rmtree, git_dir, ignore_errors=True)
    tmp.rename(git_dir)
    return True


async def write_patch(workspace: Path, dest: Path, max_bytes: int, git_dir: Path | None = None) -> int:
    """Rove 结束后调用：工作区相对基线的完整 patch（新文件、删除、二进制都算）写进 dest，返回字节数。

    git_dir 默认是原始仓库代码的基线（patch）；传这一轮的基线就是 turn_patch。
    超过 max_bytes 时不保存半截 patch（半截的 patch apply 不了），只写一行说明。
    """
    await _git(workspace, "add", "--all", "--force", "--", ".", *EXCLUDES, git_dir=git_dir)
    await _git(workspace, "diff", "--cached", "--binary", f"--output={dest}", "HEAD", git_dir=git_dir)
    size = dest.stat().st_size
    if size > max_bytes:
        dest.write_text(f"# patch 共 {size} 字节，超过上限 {max_bytes}，未保存\n")
    return size
