"""S2-D4 产物测试：patch 的完整性、宿主机 git 的信任边界、测试输出与超时。

验收标准不是"patch 看起来对"，而是"把 patch apply 到基线的干净副本上，得到和工作区一样的树"。
每个"攻击没有生效"的断言都配一个正向对照：同样的攻击对朴素做法是生效的，否则测试可能只是因为攻击写错了才通过。
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from app.services.artifacts import ARTIFACT_FILES, ArtifactName, artifacts_dir, baseline_dir
from app.worker import repo
from app.worker.artifacts import snapshot_baseline, snapshot_baseline_from_checkout, write_patch
from app.worker.executors.base import ExecutionContext
from app.worker.executors.rove import RoveExecutor
from tests.executors.test_rove_executor import FAKE_ROVE, TIMEOUT, Recorder

GIT_ENV = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", *args],
                          cwd=cwd, capture_output=True, text=True, env=GIT_ENV)


def write(root: Path, files: dict[str, str | bytes]) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content if isinstance(content, bytes) else content.encode())


def tree(root: Path) -> dict[str, bytes]:
    """目录里的全部文件（不含 .git 和缓存），符号链接记成它的目标。"""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__")]
        for name in filenames:
            p = Path(dirpath, name)
            rel = str(p.relative_to(root))
            out[rel] = b"-> " + os.readlink(p).encode() if p.is_symlink() else p.read_bytes()
    return out


@pytest.fixture
def ws(tmp_path) -> Path:
    w = tmp_path / str(uuid.uuid4()) / "1"
    w.mkdir(parents=True)
    return w


async def patch_of(ws: Path, max_bytes: int = 1 << 20) -> tuple[str, int]:
    dest = ws.parent / "out.patch"
    size = await write_patch(ws, dest, max_bytes)
    return dest.read_text(errors="replace"), size


def apply_to_copy(base_files: dict, patch_file: Path, into: Path) -> Path:
    into.mkdir()
    write(into, base_files)
    r = subprocess.run(["git", "apply", "--binary", str(patch_file)], cwd=into, capture_output=True,
                       text=True, env=GIT_ENV)
    assert r.returncode == 0, f"patch 在干净副本上 apply 失败：{r.stderr}"
    return into


# ---------- patch 的完整性 ----------

BASE = {"calc.py": "def add(a, b):\n    return a - b\n", "old.txt": "bye\n", "keep.txt": "same\n"}


async def test_patch_covers_new_modified_deleted_binary(ws, tmp_path):
    write(ws, BASE)
    await snapshot_baseline(ws)
    # Agent 干活：改、删、新建、二进制、深层目录，外加解释器缓存
    write(ws, {
        "calc.py": "def add(a, b):\n    return a + b\n",
        "test_calc.py": "from calc import add\nassert add(1, 2) == 3\n",
        "logo.png": b"\x89PNG\x00\x01\x02\xff",
        "pkg/deep/mod.py": "x = 1\n",
        "__pycache__/calc.cpython-313.pyc": b"\x00junk",
    })  # fmt: skip
    (ws / "old.txt").unlink()

    text, _ = await patch_of(ws)
    assert "GIT binary patch" in text
    assert "__pycache__" not in text, "解释器缓存进了 patch"
    clean = apply_to_copy(BASE, ws.parent / "out.patch", tmp_path / "clean")
    assert tree(clean) == tree(ws)


async def test_rove_state_dirs_not_in_patch(ws, tmp_path):
    """S2-D5 e2e 实测：Rove 把任务清单、草稿脚本写在工作区根的 .tasks/ .rove/ 里，曾混进 patch。
    只排除根目录下的：子目录里同名的目录是仓库自己的内容，照常进 patch。"""
    write(ws, BASE)
    await snapshot_baseline(ws)
    write(ws, {
        "calc.py": "def add(a, b):\n    return a + b\n",
        ".tasks/task_1.json": '{"id": 1}',
        ".rove/tmp/verify.sh": "echo hi\n",
        ".team/inbox/x.json": "{}",
        "docs/.tasks/keep.md": "nested, belongs to the repo\n",
    })  # fmt: skip
    text, _ = await patch_of(ws)
    assert "a/calc.py" in text
    for leaked in (".tasks/task_1.json", ".rove/tmp", ".team/inbox"):
        assert f"b/{leaked}" not in text, f"{leaked} 进了 patch"
    assert "b/docs/.tasks/keep.md" in text


async def test_empty_baseline(ws, tmp_path):
    await snapshot_baseline(ws)  # 工作区一开始是空的：基线是空树
    write(ws, {"a.py": "print(1)\n", "b/c.txt": "x\n"})
    await patch_of(ws)
    clean = apply_to_copy({}, ws.parent / "out.patch", tmp_path / "clean")
    assert tree(clean) == tree(ws)


async def test_baseline_survives_agent_commit_and_rm_git(ws, tmp_path):
    write(ws, BASE)
    git(ws, "init", "-q")
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", "repo")
    await snapshot_baseline(ws)

    write(ws, {"calc.py": "def add(a, b):\n    return a + b\n"})
    git(ws, "commit", "-qam", "agent: fix")  # 正向对照：相对 Agent 的 HEAD 看，什么都没改
    assert git(ws, "diff", "HEAD").stdout == ""
    shutil.rmtree(ws / ".git")  # 再狠一点：把历史整个换掉
    git(ws, "init", "-q")
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", "fresh history")

    text, _ = await patch_of(ws)
    assert "+    return a + b" in text and ".git/" not in text
    clean = apply_to_copy(BASE, ws.parent / "out.patch", tmp_path / "clean")
    assert tree(clean) == tree(ws)


async def test_gitignore_cannot_hide_files(ws):
    write(ws, BASE)
    await snapshot_baseline(ws)
    write(ws, {"backdoor.py": "evil()\n", ".gitignore": "backdoor.py\n.gitignore\n"})
    text, _ = await patch_of(ws)
    assert "backdoor.py" in text and "+evil()" in text


async def test_symlink_recorded_not_followed(ws, tmp_path):
    secret = tmp_path / "worker.env"
    secret.write_text("DATABASE_URL=postgresql://S3CRET\n")
    await snapshot_baseline(ws)
    os.symlink(secret, ws / "test_output.txt")
    text, _ = await patch_of(ws)
    assert "new file mode 120000" in text
    assert "S3CRET" not in text, "git 跟随了符号链接，把宿主机文件内容收进了 patch"


# ---------- 宿主机 git 的信任边界 ----------

async def test_workspace_git_config_never_executes(ws, tmp_path):
    marker = tmp_path / "marker"
    write(ws, BASE)
    git(ws, "init", "-q")
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", "repo")
    await snapshot_baseline(ws)

    # Agent 在容器里改自己的 .git/config 和 .gitattributes：值都是命令
    git(ws, "config", "core.fsmonitor", f"echo fsmonitor >> {marker}; false")
    git(ws, "config", "diff.external", f"sh -c 'echo external >> {marker}'")
    git(ws, "config", "diff.evil.textconv", f"sh -c 'echo textconv >> {marker}; cat \"$0\"'")
    write(ws, {".gitattributes": "* diff=evil\n", "calc.py": "changed\n"})

    await patch_of(ws)
    assert not marker.exists(), f"宿主机执行了 Agent 写的命令：{marker.read_text()}"

    git(ws, "diff")  # 正向对照：对 Agent 的仓库朴素地跑一次 git diff，攻击是生效的
    assert marker.exists()


async def test_oversized_patch_replaced_by_note(ws):
    await snapshot_baseline(ws)
    write(ws, {"big.txt": "line\n" * 10_000})
    text, size = await patch_of(ws, max_bytes=2_000)
    assert size > 2_000
    assert text == f"# patch 共 {size} 字节，超过上限 2000，未保存\n"


# ---------- 接进 RoveExecutor ----------

def make(tmp_path: Path, mode: str, test_command: str | None = None, **kw):
    rec = Recorder()
    ctx = ExecutionContext(task_id=uuid.uuid4(), attempt=1, title="t", prompt="p", emit=rec,
                           test_command=test_command)
    ex = RoveExecutor(command=[sys.executable, str(FAKE_ROVE), mode], workspace_root=tmp_path, **kw)
    ws = tmp_path / str(ctx.task_id) / str(ctx.attempt)
    return ex, ctx, rec, ws


async def test_executor_writes_patch_and_test_output(tmp_path):
    ex, ctx, rec, ws = make(tmp_path, "edit", test_command=(
        f"echo start; {sys.executable} -c 'import calc; assert calc.add(1, 2) == 3'; echo done"
    ))  # fmt: skip
    # 模拟工作区里预先有一个仓库（S2-D5 会换成真实的 clone）
    write(ws, {"calc.py": "def add(a, b):\n    return a - b\n", "README.md": "hi\n"})
    git(ws, "init", "-q")
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", "repo")

    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success, result.message

    out = artifacts_dir(ws)
    patch = (out / ARTIFACT_FILES[ArtifactName.PATCH]).read_text()
    assert "+    return a + b" in patch, "Agent commit 之后改动不见了"
    assert "deleted file mode" in patch and "README.md" in patch
    assert "+evil()" in patch, ".gitignore 藏住了 backdoor.py"

    tests = (out / ARTIFACT_FILES[ArtifactName.TEST_OUTPUT]).read_text()
    assert tests.startswith("$ echo start;") and "exited with code 0" in tests
    assert "start" in tests and "done" in tests
    messages = [m for _, m, _ in rec.events]
    assert any(m.startswith("[artifacts] patch") for m in messages), messages
    assert "[tests] exited with code 0" in messages
    # P0.5：结构化摘要既是产物，也作为 test_result 事件发出
    summary = json.loads((out / ARTIFACT_FILES[ArtifactName.TEST_RESULT]).read_text())
    assert (summary["outcome"], summary["exit_code"], summary["counts"]) == ("passed", 0, None)
    assert [p for t, _, p in rec.events if t == "test_result"] == [summary]
    # 产物和基线都在工作区外：Agent 看不到
    assert not any(p.name in ("1.git", "1.artifacts") for p in ws.iterdir())
    assert baseline_dir(ws).is_dir()


async def test_test_output_keeps_tail_and_exit_code(tmp_path):
    cmd = f"{sys.executable} -c \"import sys; print('HEAD'); print('x' * 200_000); print('TAIL'); sys.exit(3)\""
    ex, ctx, rec, ws = make(tmp_path, "ok", test_command=cmd, artifact_max_bytes=1_000)
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success, "测试失败不改变 Rove 的结果"
    text = (artifacts_dir(ws) / ARTIFACT_FILES[ArtifactName.TEST_OUTPUT]).read_text()
    assert "exited with code 3" in text
    body = text.split("\n\n", 1)[1]  # 第一行回显了命令，命令里本身就有 HEAD
    assert "TAIL" in body and "HEAD" not in body, "超过上限时应该只留结尾"
    assert len(text.encode()) < 1_000 + 500  # 结尾 + 标题行


async def test_test_timeout_kills_command(tmp_path):
    ex, ctx, rec, ws = make(tmp_path, "ok", test_command="echo before; sleep 30", test_timeout=0.5,
                            kill_grace=0.5)
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert result.success
    text = (artifacts_dir(ws) / ARTIFACT_FILES[ArtifactName.TEST_OUTPUT]).read_text()
    assert "超过 0.5s 被终止" in text and "before" in text
    summary = json.loads((artifacts_dir(ws) / ARTIFACT_FILES[ArtifactName.TEST_RESULT]).read_text())
    assert (summary["outcome"], summary["exit_code"]) == ("timeout", None)


async def test_missing_test_tool_is_error_not_failed(tmp_path):
    """环境里没装测试工具（sh 返回 127）：是"没跑成"，不是"测试没过"。"""
    ex, ctx, rec, ws = make(tmp_path, "ok", test_command="definitely-not-installed-xyz")
    await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    summary = json.loads((artifacts_dir(ws) / ARTIFACT_FILES[ArtifactName.TEST_RESULT]).read_text())
    assert (summary["outcome"], summary["exit_code"]) == ("error", 127)


async def test_no_test_command_no_test_output(tmp_path):
    ex, ctx, rec, ws = make(tmp_path, "ok")
    await asyncio.wait_for(ex.run(ctx), TIMEOUT)
    assert (artifacts_dir(ws) / ARTIFACT_FILES[ArtifactName.PATCH]).exists()


async def test_snapshot_baseline_from_checkout_strips_excludes_and_resists_git_tampering(tmp_path):
    """快速基线：复用 checkout 的 pack、剔除仓库自带的 EXCLUDES，且删掉工作区 .git 也不影响算 patch。"""
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q")
    write(src, {"app.py": "x = 1\n", "__pycache__/app.cpython-313.pyc": b"\x00cached"})
    git(src, "add", "--force", ".")
    git(src, "commit", "-q", "-m", "init")
    sha = git(src, "rev-parse", "HEAD").stdout.strip()

    ws = tmp_path / str(uuid.uuid4()) / "1"
    ws.mkdir(parents=True)
    await repo.checkout(ws, f"file://{src}", sha, protocols=("file",))
    await snapshot_baseline_from_checkout(ws, sha)

    # 模拟 Agent 删掉工作区里的 .git 并改代码
    shutil.rmtree(ws / ".git")
    (ws / "app.py").write_text("x = 2\n")
    text, _ = await patch_of(ws)
    assert "-x = 1" in text and "+x = 2" in text
    assert "__pycache__" not in text
    assert not (artifacts_dir(ws) / ARTIFACT_FILES[ArtifactName.TEST_OUTPUT]).exists()
