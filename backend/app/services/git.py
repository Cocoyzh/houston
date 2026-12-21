"""提交时把分支 / tag 解析成完整 commit SHA（S2-D5）。

为什么在提交时解析，而不是等 worker 执行时：任务创建那一刻就钉死版本，
之后重试、重派拿到的都是同一份代码；worker 按 SHA fetch，不受分支后续 push 影响。

ls-remote 只问服务器"这个 ref 现在指向哪个 SHA"，不下载任何对象，所以可以在 API 进程里跑。
但它仍然是一次跨公网的调用，调用方必须保证此时没有持有数据库事务（见 api/tasks.py）。

安全上：
- 参数列表直接 exec，不经过 shell；URL 前加 --，后面的值不会被当成选项。
- 隔离 git 配置：宿主机 ~/.gitconfig 里的 credential.helper（如 osxkeychain）会让 git 用你自己的身份去访问。
- GIT_TERMINAL_PROMPT=0：遇到需要认证的仓库直接失败，而不是卡住等用户名直到超时。
- protocol.allow=never + protocol.https.allow=always：schema 已经只放行 https，这里按 git 自己的解析再拦一次。

已知限制：
- 没有做 SSRF 防护，repo_url 可以指向内网地址（如 https://10.0.0.1/），API 进程会去连它。
- 这里只能保证拿到"一个 40/64 位的对象 ID"，不能保证它是 commit：ls-remote 的输出不带对象类型，
  tag 可以指向 tree 或 blob（实测 annotated tag → tree 时，^{} 行给出的就是 tree 的 SHA），
  恶意服务器更可以随便声明。所以类型检查放在 worker 拉取之后：fetch 完用
  `git cat-file -t <sha>` 确认是 commit，不是就让任务以永久错误失败。
- 取消如果恰好落在"进程已经 fork、create_subprocess_exec 还没返回"的窗口里，拿不到 proc，
  也就清理不了：git 会在后台跑到自己结束。窗口很小（只有建管道那一段），暂不处理。
"""

import asyncio
import os
import re
import signal

from app.core.config import settings

_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")

# exit 128 时，stderr 里出现这些文字说明"仓库本身拿不到"，重试没有用。
# GitHub 对不存在的仓库和私有仓库返回同样的 401，git 会尝试要用户名，于是报 could not read Username。
# LC_ALL=C 保证 git 输出英文，匹配不会因为语言环境失效
PERMANENT_128 = (
    "could not read username",
    "terminal prompts disabled",
    "repository not found",
    "authentication failed",
    "the requested url returned error: 404",
)
# 故意不收 403：GitHub 的限流也返回 403，那是暂时的


class GitResolveError(Exception):
    """基类：解析失败。"""


class RefNotFound(GitResolveError):
    """仓库不存在 / 不可访问，或 ref 不存在：请求本身有问题，重试没有用（→ 422）。"""


class GitUnavailable(GitResolveError):
    """超时、网络错误或无法归类的失败：可能是暂时的，客户端可以退避重试（→ 503）。"""


# 出网代理是部署方的配置，不是用户输入，原样透传；不透传的话，必须走代理的环境里 ls-remote 全部超时
_PROXY_ENV = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
              "https_proxy", "http_proxy", "all_proxy", "no_proxy")  # fmt: skip


def git_env() -> dict[str, str]:
    # 不继承宿主机环境：只给 PATH、代理和必要的开关，避免带进 GIT_ASKPASS、SSH_AUTH_SOCK、各种 token
    env = {k: os.environ[k] for k in _PROXY_ENV if k in os.environ}
    env.update({
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    })
    return env


def _wanted_refs(ref: str | None) -> list[str]:
    if ref is None:
        return ["HEAD"]  # 远端默认分支
    # annotated tag 本身是一个 tag 对象，^{} 剥开它，得到它指向的 commit
    return [f"refs/heads/{ref}", f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}"]


def _pick(ref: str | None, advertised: dict[str, str]) -> str | None:
    """从 ls-remote 的结果里挑出要钉的 commit SHA。顺序与 git rev-parse 一致：tag 优先于同名分支。"""
    if ref is None:
        return advertised.get("HEAD")
    tag = f"refs/tags/{ref}"
    if tag in advertised:
        # 有 ^{} 行说明是 annotated tag，取剥开后的 commit；没有就是 lightweight tag，本身就指向 commit
        return advertised.get(tag + "^{}", advertised[tag])
    return advertised.get(f"refs/heads/{ref}")


async def resolve_ref(repo_url: str, ref: str | None, timeout: float | None = None) -> str:
    """返回 ref 当前指向的完整 commit SHA；ref 为 None 时取远端默认分支。"""
    timeout = settings.git_resolve_timeout if timeout is None else timeout
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-c", "protocol.allow=never",
            "-c", "protocol.https.allow=always",
            "ls-remote", "--", repo_url, *_wanted_refs(ref),
            env=git_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # 自成一个进程组：真正联网的是 git 拉起的子进程 git-remote-https，它继承了我们的管道。
            # 只杀 git 的话它还活着、管道不关，proc.wait() 会一直等它自己结束，超时形同虚设
            start_new_session=True,
        )  # fmt: skip
    except OSError as e:
        # 进程没起来：git 没装（FileNotFoundError）、文件描述符耗尽（EMFILE）、fork 失败（EAGAIN）等。
        # 都是服务端的问题，不是请求的错，按 503 处理，而不是让它变成 500
        raise GitUnavailable(f"failed to start git: {e}") from None
    try:
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except BaseException:
            # 只在超时 / 取消时清理，并且不看 proc.returncode：git 自己可能已经退出（returncode 有值），
            # 但它的子进程还活着、还拿着管道——communicate() 没读完正是因为这个。
            # 只要组里还有进程，内核就不会把这个进程组号分给别人，所以这里 killpg 不会误杀。
            # 正常返回时不 killpg：那时组长已被回收，组可能已经空了，组号可能已被别的请求的 git 复用
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                # 组里没有活进程了。macOS 上组里只剩僵尸（已退出、未回收）时报的是 EPERM 而不是 ESRCH（实测）
                pass
            await proc.wait()
            raise
    except TimeoutError:
        raise GitUnavailable(f"git ls-remote timed out after {timeout:.0f}s") from None

    if proc.returncode != 0:
        msg = err.decode(errors="replace").strip()
        if proc.returncode == 128 and any(s in msg.lower() for s in PERMANENT_128):
            raise RefNotFound("repository not found or not accessible")
        # 无法归类的失败按"暂时的"处理：误判成 503，客户端多退避重试几次；
        # 误判成 422，客户端会放弃一个本来合法的任务——后者更糟
        raise GitUnavailable(f"git ls-remote failed (exit {proc.returncode}): {msg[-300:]}")

    advertised: dict[str, str] = {}
    for line in out.decode(errors="replace").splitlines():
        sha, _, name = line.partition("\t")
        advertised[name] = sha

    sha = _pick(ref, advertised)
    if sha is None:
        raise RefNotFound(f"ref not found: {ref or 'HEAD'}")
    if not _SHA.fullmatch(sha):
        # 服务器返回了不像 SHA 的东西：不存进数据库（CHECK 约束也会拒绝），当作服务端异常
        raise GitUnavailable("git ls-remote returned a malformed object id")
    return sha
