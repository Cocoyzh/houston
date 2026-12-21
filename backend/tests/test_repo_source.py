"""S2-D5：POST /tasks 带仓库来源。

API 层把 resolve_ref 换成假的，测流程（预查 → 解析 → 入库）；
resolve_ref 本身用 PATH 上的假 git 测，输出和退出码完全可控，不依赖网络。
"""
import os
import stat
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

import app.api.tasks as tasks_api
from app.models.task import Task
from app.services import git as git_service
from app.services.git import GitUnavailable, RefNotFound, _pick, resolve_ref

REPO = "https://github.com/octocat/hello-world.git"
SHA = "a" * 40
BODY = {"title": "fix bug", "prompt": "make the failing test pass", "repo_url": REPO, "ref": "main"}


async def count_tasks(db: AsyncSession) -> int:
    return await db.scalar(select(func.count()).select_from(Task))


@pytest.fixture
def fake_resolve(monkeypatch):
    """可编程的假 resolve_ref：按顺序返回 / 抛出 results 里的值，并记录调用。"""
    state = {"calls": [], "results": [SHA], "checked_out": []}

    async def fake(repo_url, ref, timeout=None):
        state["calls"].append((repo_url, ref))
        state["checked_out"].append(state.get("engine") and state["engine"].pool.checkedout())
        result = state["results"].pop(0) if len(state["results"]) > 1 else state["results"][0]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(tasks_api, "resolve_ref", fake)
    return state


async def test_repo_task_stores_resolved_sha(client: AsyncClient, db_session, fake_resolve):
    r = await client.post("/tasks", json=BODY)
    assert r.status_code == 201
    assert r.json()["repo_url"] == REPO and r.json()["commit_sha"] == SHA
    assert fake_resolve["calls"] == [(REPO, "main")]
    task = await db_session.get(Task, r.json()["id"])
    assert task.commit_sha == SHA
    assert r.json()["ref"] == "main" and task.ref == "main"   # P0.5：记下用户填的分支，重跑时沿用


async def test_task_without_repo_does_not_call_git(client: AsyncClient, fake_resolve):
    r = await client.post("/tasks", json={"title": "research", "prompt": "survey X"})
    assert r.status_code == 201
    assert r.json()["repo_url"] is None and r.json()["commit_sha"] is None
    assert fake_resolve["calls"] == []


async def test_retry_with_same_key_skips_git(client: AsyncClient, fake_resolve):
    h = {"Idempotency-Key": "k-retry"}
    first = await client.post("/tasks", json=BODY, headers=h)
    second = await client.post("/tasks", json=BODY, headers=h)
    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json()["id"] == first.json()["id"]
    assert second.json()["commit_sha"] == SHA  # 预查返回的对象在 commit 之后仍可序列化
    assert len(fake_resolve["calls"]) == 1


async def test_retry_during_git_outage_still_returns_existing_task(
    client: AsyncClient, db_session, fake_resolve
):
    """第一次成功但响应丢了；重试时 GitHub 挂了。预查让重试拿到 200，而不是误报 503。"""
    fake_resolve["results"] = [SHA, GitUnavailable("down")]
    h = {"Idempotency-Key": "k-outage"}
    first = await client.post("/tasks", json=BODY, headers=h)
    retry = await client.post("/tasks", json=BODY, headers=h)
    assert retry.status_code == 200 and retry.json()["id"] == first.json()["id"]
    assert await count_tasks(db_session) == 1


@pytest.mark.parametrize("with_key", [False, True])
async def test_git_call_holds_no_db_connection(
    client: AsyncClient, engine: AsyncEngine, fake_resolve, with_key
):
    """ls-remote 期间这个请求不占连接：带 key 时预查的事务必须先结束。"""
    fake_resolve["engine"] = engine
    headers = {"Idempotency-Key": "k-conn"} if with_key else {}
    r = await client.post("/tasks", json=BODY, headers=headers)
    assert r.status_code == 201
    assert fake_resolve["checked_out"] == [0]


async def test_ref_not_found_is_422_and_creates_nothing(client, db_session, fake_resolve):
    fake_resolve["results"] = [RefNotFound("ref not found: nope")]
    r = await client.post("/tasks", json=BODY)
    assert r.status_code == 422
    assert await count_tasks(db_session) == 0


async def test_git_unavailable_is_503_and_creates_nothing(client, db_session, fake_resolve):
    fake_resolve["results"] = [GitUnavailable("timeout")]
    r = await client.post("/tasks", json=BODY, headers={"Idempotency-Key": "k-503"})
    assert r.status_code == 503
    assert r.headers["retry-after"] == "5"
    assert await count_tasks(db_session) == 0
    # 恢复后用同一个 key 重试：正常创建
    fake_resolve["results"] = [SHA]
    r = await client.post("/tasks", json=BODY, headers={"Idempotency-Key": "k-503"})
    assert r.status_code == 201


async def test_check_constraint_rejects_unpaired_repo(db_session: AsyncSession):
    """数据库层兜底：绕过 API 直接写，只有 URL 没有 SHA 也进不去。"""
    from sqlalchemy.exc import IntegrityError

    from app.core.config import settings
    from app.models.user import User

    db_session.add(User(id=settings.dev_user_id, username="dev"))
    await db_session.flush()
    db_session.add(Task(user_id=settings.dev_user_id, title="t", prompt="p", repo_url=REPO))
    with pytest.raises(IntegrityError, match="ck_tasks_repo_url_commit_sha_paired"):
        await db_session.flush()


# ---------- resolve_ref 本身 ----------

TAG_OBJ = "b" * 40
TAG_COMMIT = "c" * 40
BRANCH = "d" * 40


@pytest.mark.parametrize(
    ("ref", "advertised", "expected"),
    [
        (None, {"HEAD": SHA}, SHA),
        ("main", {"refs/heads/main": BRANCH}, BRANCH),
        # annotated tag：取 ^{} 剥开后的 commit，不是 tag 对象本身
        ("v1", {"refs/tags/v1": TAG_OBJ, "refs/tags/v1^{}": TAG_COMMIT}, TAG_COMMIT),
        # lightweight tag：没有 ^{} 行，本身就指向 commit
        ("v1", {"refs/tags/v1": TAG_COMMIT}, TAG_COMMIT),
        # 同名时 tag 优先，和 git rev-parse 一致
        ("x", {"refs/heads/x": BRANCH, "refs/tags/x": TAG_COMMIT}, TAG_COMMIT),
        ("nope", {"refs/heads/main": BRANCH}, None),
        # ls-remote 的模式按尾部匹配，可能带回更长的同尾 ref：必须精确比较
        ("main", {"refs/heads/feature/refs/heads/main": BRANCH}, None),
    ],
)
def test_pick(ref, advertised, expected):
    assert _pick(ref, advertised) == expected


@pytest.fixture
def fake_git(tmp_path: Path, monkeypatch):
    """在 PATH 最前面放一个假 git：打印 stdout、stderr，按给定退出码退出；记下 argv 和 pid。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    argv_file = tmp_path / "argv"
    pid_file = tmp_path / "pid"
    child_file = tmp_path / "child"

    def install(
        stdout: str = "", stderr: str = "", code: int = 0, sleep: float = 0, detach: bool = False
    ):
        """detach=True：git 自己立刻退出，子进程继续拿着管道（returncode 有值，但 communicate 不返回）。"""
        script = bin_dir / "git"
        script.write_text(
            "#!/bin/sh\n"
            f'echo $$ > "{pid_file}"\n'
            f'printf "%s\\n" "$@" > "{argv_file}"\n'
            # 模拟 git-remote-https：真正干活的是子进程，而且继承了 stdout / stderr
            f'sleep {sleep} & echo $! > "{child_file}"; {"" if detach else "wait"}\n'
            f"printf '%s' '{stdout}'\n"
            f"printf '%s' '{stderr}' >&2\n"
            f"exit {code}\n"
        )
        script.chmod(script.stat().st_mode | stat.S_IEXEC)

    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    install.argv = lambda: argv_file.read_text().splitlines()
    install.pid = lambda: int(pid_file.read_text())
    install.child_pid = lambda: int(child_file.read_text())
    return install


async def test_resolve_ok_and_argv(fake_git):
    fake_git(stdout=f"{SHA}\trefs/heads/main\n")
    assert await resolve_ref(REPO, "main") == SHA
    argv = fake_git.argv()
    # URL 前有 --；只放行 https
    assert argv[argv.index("ls-remote") + 1 : argv.index("ls-remote") + 3] == ["--", REPO]
    assert "protocol.allow=never" in argv and "protocol.https.allow=always" in argv


@pytest.mark.parametrize(
    "stderr",
    [
        "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
        "remote: Repository not found.\nfatal: repository 'x' not found",
        "fatal: unable to access 'x': The requested URL returned error: 404",
    ],
)
async def test_permanent_128_is_ref_not_found(fake_git, stderr):
    fake_git(stderr=stderr, code=128)
    with pytest.raises(RefNotFound):
        await resolve_ref(REPO, None)


@pytest.mark.parametrize(
    "stderr",
    [
        "fatal: unable to access 'x': Could not resolve host: github.com",
        "fatal: unable to access 'x': The requested URL returned error: 403",  # 可能是限流
        "fatal: unable to access 'x': The requested URL returned error: 502",
        "something git never said before",
    ],
)
async def test_unknown_or_transient_128_is_unavailable(fake_git, stderr):
    fake_git(stderr=stderr, code=128)
    with pytest.raises(GitUnavailable):
        await resolve_ref(REPO, None)


async def test_ref_missing_from_output_is_not_found(fake_git):
    fake_git(stdout=f"{SHA}\trefs/heads/other\n")
    with pytest.raises(RefNotFound):
        await resolve_ref(REPO, "main")


async def test_malformed_sha_is_rejected(fake_git):
    fake_git(stdout="NOT-A-SHA\tHEAD\n")
    with pytest.raises(GitUnavailable):
        await resolve_ref(REPO, None)


async def _wait_for_file(path_fn, limit: float = 10.0) -> None:
    """新写出的脚本在 macOS 上首次 exec 可能要两三秒（实测 2.6s），先等假 git 真正跑起来。"""
    import asyncio

    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while True:
        try:
            path_fn()
            return
        except (FileNotFoundError, ValueError):
            if loop.time() > deadline:
                raise
            await asyncio.sleep(0.05)


def _assert_gone(pid: int, limit: float = 2.0) -> None:
    """等 pid 消失：已被杀掉且回收，不存在，也不是僵尸。

    要轮询而不是查一次：SIGKILL 是异步送达的；孙进程不是我们的子进程，proc.wait() 不会等它。
    """
    import time

    deadline = time.monotonic() + limit
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        if time.monotonic() > deadline:
            pytest.fail(f"process {pid} still alive after {limit}s")
        time.sleep(0.02)


async def test_timeout_kills_whole_process_group(fake_git):
    """超时要按时返回，并且连 git 的子进程一起杀掉。

    只杀 git 时，子进程继承的管道不关，proc.wait() 会等满子进程的 30 秒（实测 30.4s）。
    """
    import asyncio
    import time

    fake_git(sleep=30)
    t0 = time.monotonic()
    task = asyncio.create_task(resolve_ref(REPO, None, timeout=4))
    await _wait_for_file(fake_git.child_pid)
    with pytest.raises(GitUnavailable, match="timed out"):
        await task
    assert time.monotonic() - t0 < 10
    _assert_gone(fake_git.pid())
    _assert_gone(fake_git.child_pid())  # 孙进程也没了：没有孤儿


async def test_cancel_kills_whole_process_group(fake_git):
    """请求被取消（客户端断开、服务关闭）时同样整组清理，并且取消照常传播。"""
    import asyncio
    import time

    fake_git(sleep=30)
    task = asyncio.create_task(resolve_ref(REPO, None, timeout=60))
    await _wait_for_file(fake_git.child_pid)
    t0 = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - t0 < 5
    _assert_gone(fake_git.pid())
    _assert_gone(fake_git.child_pid())


@pytest.mark.parametrize("how", ["timeout", "cancel"])
async def test_child_holding_pipes_is_killed_after_parent_exits(fake_git, how):
    """git 已经退出（returncode 有值），子进程还拿着管道：清理不能只看 returncode。

    只在 returncode is None 时才 killpg 的写法会漏掉这个子进程，它会在后台活满 30 秒。
    """
    import asyncio

    fake_git(sleep=30, detach=True)
    task = asyncio.create_task(resolve_ref(REPO, None, timeout=4 if how == "timeout" else 60))
    await _wait_for_file(fake_git.child_pid)
    if how == "timeout":
        with pytest.raises(GitUnavailable, match="timed out"):
            await task
    else:
        _assert_gone(fake_git.pid())  # 先确认父进程已经退出并被回收，场景才成立
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    _assert_gone(fake_git.pid())
    _assert_gone(fake_git.child_pid())


async def test_git_not_installed_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))  # 空目录：找不到 git
    with pytest.raises(GitUnavailable, match="failed to start git"):
        await resolve_ref(REPO, None)


async def test_spawn_failure_is_503_via_api(client: AsyncClient, db_session, monkeypatch):
    """fd 耗尽之类的启动失败走到 HTTP 层是 503 + Retry-After，而不是 500。"""
    import errno

    async def boom(*args, **kwargs):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(git_service.asyncio, "create_subprocess_exec", boom)
    r = await client.post("/tasks", json=BODY)
    assert r.status_code == 503
    assert r.headers["retry-after"] == "5"
    assert await count_tasks(db_session) == 0


def test_git_env_is_isolated(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    monkeypatch.setenv("GIT_ASKPASS", "/bin/echo")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:8080")
    env = git_service.git_env()
    assert "GITHUB_TOKEN" not in env and "GIT_ASKPASS" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["HTTPS_PROXY"] == "http://proxy:8080"
