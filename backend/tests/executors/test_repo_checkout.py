"""S2-D5：worker 按 commit_sha 拉取仓库。

源仓库都在 tmp_path 里现场搭，用 file:// 拉取（protocols=("file",) 只有测试会传）。
"""
import asyncio
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from app.services.artifacts import ARTIFACT_FILES, ArtifactName, artifacts_dir
from app.worker import repo
from app.worker.executors.base import ExecutionContext
from app.worker.executors.rove import RoveExecutor
from app.worker.repo import CheckoutError, CheckoutRejected, CheckoutUnavailable, checkout
from tests.executors.test_rove_executor import FAKE_ROVE, TIMEOUT, Recorder

GIT_ENV = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}  # fmt: skip
FILE = ("file",)


def git(cwd: Path, *args: str, stdin: str | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, input=stdin,
                       capture_output=True, text=True, check=True)  # fmt: skip
    return r.stdout.strip()


def make_repo(root: Path, files: dict[str, str]) -> tuple[str, str]:
    """建一个源仓库，返回 (file:// URL, commit SHA)。"""
    root.mkdir(parents=True)
    git(root, "init", "-q")
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    return f"file://{root}", git(root, "rev-parse", "HEAD")


@pytest.fixture
def src(tmp_path):
    return make_repo(tmp_path / "src", {"a.txt": "hello\n", "pkg/b.py": "x = 1\n"})


@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "ws"
    w.mkdir()
    return w


def checked_out(ws: Path) -> set[str]:
    return {str(p.relative_to(ws)) for p in ws.rglob("*") if p.is_file() and ".git" not in p.parts}


async def test_checkout_ok(src, ws):
    url, sha = src
    stats = await checkout(ws, url, sha, protocols=FILE)
    assert checked_out(ws) == {"a.txt", "pkg/b.py"}
    assert (ws / "a.txt").read_text() == "hello\n"
    assert git(ws, "rev-parse", "HEAD") == sha
    assert (stats.files, stats.total_bytes, stats.fetch_attempts) == (2, 12, 1)
    # --depth=1：只有这一个 commit，没有历史
    assert git(ws, "rev-list", "--count", "HEAD") == "1"


async def test_pins_sha_not_branch(tmp_path, ws):
    """分支后来又有新提交，拉到的仍是钉住的那个。"""
    root = tmp_path / "src"
    url, old = make_repo(root, {"v.txt": "1\n"})
    (root / "v.txt").write_text("2\n")
    git(root, "commit", "-qam", "next")
    await checkout(ws, url, old, protocols=FILE)
    assert (ws / "v.txt").read_text() == "1\n"


@pytest.mark.parametrize("kind", ["tree", "blob"])
async def test_non_commit_is_rejected(src, ws, kind):
    """按 tree / blob 的 SHA 也能 fetch 成功，只有 cat-file 能拦住。"""
    url, sha = src
    root = Path(url.removeprefix("file://"))
    target = git(root, "rev-parse", f"{sha}^{{tree}}" if kind == "tree" else f"{sha}:a.txt")
    with pytest.raises(CheckoutRejected, match=f"is a {kind}"):
        await checkout(ws, url, target, protocols=FILE)
    assert checked_out(ws) == set()


def make_annotated_tag(url: str, sha: str) -> str:
    """在源仓库上打一个 annotated tag，返回 tag 对象本身的 SHA（不是它指向的 commit）。"""
    root = Path(url.removeprefix("file://"))
    git(root, "tag", "-a", "v1", "-m", "release", sha)
    return git(root, "rev-parse", "refs/tags/v1")


async def test_tag_object_is_rejected(src, ws):
    """tag 和 tree / blob 不一样：后面的 git 命令不会报错，而是静默剥开成 commit（见下面的对照）。"""
    url, sha = src
    tag_sha = make_annotated_tag(url, sha)
    assert tag_sha != sha
    with pytest.raises(CheckoutRejected, match="is a tag"):
        await checkout(ws, url, tag_sha, protocols=FILE)
    assert checked_out(ws) == set()


def test_plain_checkout_silently_peels_tag(src, tmp_path):
    """正向对照：没有 cat-file 检查时，按 tag SHA 的 fetch 和 checkout 都成功，
    但 HEAD 是 tag 指向的 commit——检出的代码和记录的 SHA 不是同一个对象。"""
    url, sha = src
    tag_sha = make_annotated_tag(url, sha)
    w = tmp_path / "w"
    w.mkdir()
    git(w, "init", "-q")
    git(w, "-c", "protocol.file.allow=always", "fetch", "-q", "--depth=1", "--", url, tag_sha)
    git(w, "checkout", "-q", "--detach", tag_sha)
    assert git(w, "rev-parse", "HEAD") == sha != tag_sha


async def test_too_many_files_rejected_before_checkout(src, ws):
    url, sha = src
    with pytest.raises(CheckoutRejected, match="more than 1 files"):
        await checkout(ws, url, sha, protocols=FILE, max_files=1)
    assert checked_out(ws) == set()  # 一个文件都没写出来


async def test_too_large_rejected_before_checkout(src, ws):
    url, sha = src
    with pytest.raises(CheckoutRejected, match="larger than"):
        await checkout(ws, url, sha, protocols=FILE, max_bytes=10)
    assert checked_out(ws) == set()


def make_bomb(root: Path, levels: int = 5) -> tuple[str, str]:
    """8 个对象（levels=5）展开成 10**(levels+1) 个路径：每层 10 个条目都指向下一层同一个 tree。"""
    root.mkdir()
    git(root, "init", "-q")
    blob = git(root, "hash-object", "-w", "--stdin", stdin="x")
    tree = git(root, "mktree", stdin="".join(f"100644 blob {blob}\tf{i}\n" for i in range(10)))
    for _ in range(levels):
        tree = git(root, "mktree", stdin="".join(f"040000 tree {tree}\td{i}\n" for i in range(10)))
    return f"file://{root}", git(root, "commit-tree", tree, "-m", "bomb")


async def test_git_bomb_is_stopped_early(tmp_path, ws):
    """1,000,000 个路径：数到上限就停，不写盘。外面套一层超时：清理卡住时测试失败而不是一起卡住。"""
    url, sha = make_bomb(tmp_path / "bomb")
    with pytest.raises(CheckoutRejected, match="more than"):
        await asyncio.wait_for(checkout(ws, url, sha, protocols=FILE), 20)
    assert checked_out(ws) == set()


async def test_abort_with_full_buffer_does_not_hang(tmp_path, ws, monkeypatch):
    """回归：中止时 asyncio 已经因为缓冲区超过 128 KiB 暂停了读取，不读空管道的话 wait() 永远不返回。

    先让 ls-tree 跑 0.5 秒把缓冲区灌满再开始读，稳定复现（修复前 3/3 卡死）。
    """
    url, sha = make_bomb(tmp_path / "bomb")
    real = repo._start

    async def slow_start(workspace, args, **kw):
        proc = await real(workspace, args, **kw)
        if "ls-tree" in args:
            await asyncio.sleep(0.5)
        return proc

    monkeypatch.setattr(repo, "_start", slow_start)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    with pytest.raises(CheckoutRejected, match="more than 10 files"):
        await asyncio.wait_for(checkout(ws, url, sha, protocols=FILE, max_files=10), 20)
    # 还要比 DRAIN_TIMEOUT 快：不读空管道时，那个兜底超时会把"卡死"掩盖成"慢 10 秒"（变异测试实测 10.9s）
    assert loop.time() - t0 < repo.DRAIN_TIMEOUT / 2


def spy_fetch(monkeypatch) -> list:
    calls = []
    real = repo._fetch_once

    async def spy(*a, **kw):
        calls.append(1)
        return await real(*a, **kw)

    monkeypatch.setattr(repo, "_fetch_once", spy)
    return calls


async def test_https_only_by_default(src, ws, monkeypatch):
    """生产调用不传 protocols：file:// 被 git 自己拒绝，归为永久失败，只 fetch 一次。"""
    url, sha = src
    calls = spy_fetch(monkeypatch)
    with pytest.raises(CheckoutRejected, match="not allowed"):
        await checkout(ws, url, sha)
    assert len(calls) == 1


async def test_unknown_sha_is_rejected_without_retry(src, ws, monkeypatch):
    url, _ = src
    calls = spy_fetch(monkeypatch)
    with pytest.raises(CheckoutRejected, match="not our ref"):
        await checkout(ws, url, "e" * 40, protocols=FILE)
    assert len(calls) == 1


@pytest.fixture
def flaky_fetch(monkeypatch):
    """前 n 次 fetch 抛暂时性错误，之后走真实 fetch。"""
    monkeypatch.setattr(repo, "BACKOFF_BASE", 0.0)
    state = {"fail": 0, "calls": 0}
    real = repo._fetch_once

    async def fake(*a, **kw):
        state["calls"] += 1
        if state["calls"] <= state["fail"]:
            raise CheckoutUnavailable("connection reset")
        return await real(*a, **kw)

    monkeypatch.setattr(repo, "_fetch_once", fake)
    return state


async def test_transient_fetch_failure_is_retried(src, ws, flaky_fetch):
    url, sha = src
    flaky_fetch["fail"] = 2
    stats = await checkout(ws, url, sha, protocols=FILE)
    assert stats.fetch_attempts == 3 and flaky_fetch["calls"] == 3
    assert checked_out(ws) == {"a.txt", "pkg/b.py"}


async def test_retries_are_bounded(src, ws, flaky_fetch):
    url, sha = src
    flaky_fetch["fail"] = 99
    with pytest.raises(CheckoutUnavailable):
        await checkout(ws, url, sha, protocols=FILE)
    assert flaky_fetch["calls"] == repo.FETCH_ATTEMPTS


async def test_retry_starts_from_fresh_repo(src, ws, monkeypatch):
    """被 SIGKILL 的 fetch 会留下 .git/shallow.lock；复用同一个仓库的话，之后每次重试都报 File exists。"""
    monkeypatch.setattr(repo, "BACKOFF_BASE", 0.0)
    url, sha = src
    real = repo._fetch_once
    calls = []

    async def killed_midway(workspace, *a, **kw):
        calls.append(1)
        if len(calls) == 1:
            (workspace / ".git" / "shallow.lock").touch()  # 模拟上一次 fetch 死在半路
            raise CheckoutUnavailable("git fetch timed out")
        return await real(workspace, *a, **kw)

    monkeypatch.setattr(repo, "_fetch_once", killed_midway)
    stats = await checkout(ws, url, sha, protocols=FILE)
    assert stats.fetch_attempts == 2
    assert checked_out(ws) == {"a.txt", "pkg/b.py"}


def test_leftover_shallow_lock_breaks_plain_git(src, tmp_path):
    """正向对照：上面那个测试模拟的场景是真的——锁文件留在原仓库里，fetch 就会失败。"""
    url, sha = src
    w = tmp_path / "w"
    w.mkdir()
    git(w, "init", "-q")
    (w / ".git" / "shallow.lock").touch()
    r = subprocess.run(["git", "-c", "protocol.file.allow=always", "fetch", "-q", "--depth=1", "--", url, sha],
                       cwd=w, env=GIT_ENV, capture_output=True, text=True)  # fmt: skip
    assert r.returncode == 128 and "shallow.lock" in r.stderr


async def test_gitattributes_cannot_inflate_checkout(tmp_path, ws):
    """仓库里的 .gitattributes 想让文件在写盘时变大：被 .git/info/attributes 关掉。"""
    root = tmp_path / "src"
    url, _ = make_repo(root, {"a.txt": "$Id$ hello\n"})
    (root / ".gitattributes").write_text("*.txt working-tree-encoding=UTF-32LE ident text eol=crlf\n")
    git(root, "add", ".gitattributes")
    git(root, "commit", "-qm", "attrs")
    sha = git(root, "rev-parse", "HEAD")

    await checkout(ws, url, sha, protocols=FILE)
    assert (ws / "a.txt").read_bytes() == b"$Id$ hello\n"

    # 正向对照：同一个 commit，用普通的 git clone 检出，文件会被放大
    plain = tmp_path / "plain"
    subprocess.run(["git", "clone", "-q", str(root), str(plain)], env=GIT_ENV, check=True, capture_output=True)
    assert len((plain / "a.txt").read_bytes()) > 4 * len(b"$Id$ hello\n")


async def test_sha256_repository(tmp_path, ws):
    root = tmp_path / "src256"
    root.mkdir()
    git(root, "init", "-q", "--object-format=sha256")
    (root / "f.txt").write_text("x\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "c")
    sha = git(root, "rev-parse", "HEAD")
    assert len(sha) == 64
    await checkout(ws, f"file://{root}", sha, protocols=FILE)
    assert (ws / "f.txt").read_text() == "x\n"


async def test_no_host_templates(src, ws):
    url, sha = src
    await checkout(ws, url, sha, protocols=FILE)
    assert not (ws / ".git" / "hooks").exists()


async def test_stderr_is_bounded(ws):
    """恶意服务器能通过 sideband 往 stderr 一直灌：内存里只留最后 STDERR_TAIL 字节。"""
    script = "head -c 8000000 /dev/zero | tr '\\0' x >&2; printf END >&2"
    rc, _, err = await repo._run(ws, ["sh", "-c", script], 30)
    assert rc == 0 and len(err) == repo.STDERR_TAIL and err.endswith("END")


async def test_non_empty_workspace_refused(src, ws):
    url, sha = src
    (ws / "leftover").write_text("x")
    with pytest.raises(CheckoutError, match="not empty"):
        await checkout(ws, url, sha, protocols=FILE)


# ---------- 接进 RoveExecutor ----------


def make(tmp_path: Path, mode: str, url: str, sha: str):
    rec = Recorder()
    ctx = ExecutionContext(task_id=uuid.uuid4(), attempt=1, title="t", prompt="p", emit=rec,
                           repo_url=url, commit_sha=sha)  # fmt: skip
    root = tmp_path / "workspaces"
    ex = RoveExecutor(command=[sys.executable, str(FAKE_ROVE), mode], workspace_root=root,
                      repo_protocols=FILE)  # fmt: skip
    return ex, ctx, rec, root / str(ctx.task_id) / str(ctx.attempt)


async def test_executor_checks_out_before_baseline(tmp_path):
    """检出发生在拍基线之前：patch 里 calc.py 是"修改"，不是"新增"，只包含 Agent 的改动。"""
    url, sha = make_repo(tmp_path / "src", {"calc.py": "def add(a, b):\n    return a - b\n",
                                            "README.md": "hi\n"})  # fmt: skip
    ex, ctx, rec, ws = make(tmp_path, "edit", url, sha)
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success, result.message

    patch = (artifacts_dir(ws) / ARTIFACT_FILES[ArtifactName.PATCH]).read_text()
    assert "--- a/calc.py" in patch and "-    return a - b" in patch and "+    return a + b" in patch
    assert "deleted file mode" in patch and "README.md" in patch
    assert any(m.startswith(f"[repo] 检出 {sha[:12]}：2 个文件") for _, m, _ in rec.events), rec.events


async def test_checkout_failure_means_rove_never_starts(tmp_path):
    url, _ = make_repo(tmp_path / "src", {"a.txt": "x\n"})
    ex, ctx, rec, ws = make(tmp_path, "probe", url, "e" * 40)
    with pytest.raises(CheckoutRejected):
        await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert not (ws / "probe.json").exists()
