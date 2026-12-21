"""S4-D3 检查点文件层：Agent 能改工作区里的一切，worker 读写都不能被软链接带出工作区。"""
import hashlib
import json
import os
from pathlib import Path

import pytest

from app.services.artifacts import baseline_dir
from app.worker import checkpoint_files as cf
from app.worker.checkpoint_files import CheckpointRejected, read_checkpoint, restore_workspace, write_resume_file

SECRET = b"DATABASE_URL=postgresql://worker:hunter2@db/prod\n"


def _doc(seq=1, step=0) -> bytes:
    return json.dumps({"format": 1, "seq": seq, "step": step, "messages": [{"role": "user", "content": "hi"}]}).encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def ws(tmp_path) -> Path:
    """tmp/root/<task>/<attempt>，worker 的 .env 在工作区外面。"""
    (tmp_path / "worker.env").write_bytes(SECRET)
    ws = tmp_path / "root" / "task" / "1"
    (ws / ".rove" / "checkpoints").mkdir(parents=True)
    return ws


def _ckpt_path(ws: Path, seq=1) -> Path:
    return ws / ".rove" / "checkpoints" / cf.checkpoint_name(seq)


# ---------- 读 ----------

def test_reads_valid_checkpoint(ws):
    data = _doc(seq=7, step=3)
    _ckpt_path(ws, 7).write_bytes(data)
    v = read_checkpoint(ws, seq=7, step=3, sha256=_sha(data))
    assert v.data == data and v.sha256 == _sha(data)


def test_rejects_symlinked_file(ws, tmp_path):
    _ckpt_path(ws).symlink_to(tmp_path / "worker.env")
    with pytest.raises(CheckpointRejected):
        read_checkpoint(ws, seq=1, step=0, sha256=_sha(SECRET))   # sha 都对上了也不读


@pytest.mark.parametrize("link_at", [".rove", ".rove/checkpoints"])
def test_rejects_symlinked_directory_in_the_middle(ws, tmp_path, link_at):
    """O_NOFOLLOW 只管最后一段：中间某一级是软链接，只有逐级打开才挡得住。"""
    outside = tmp_path / "outside"
    (outside / "checkpoints").mkdir(parents=True)
    data = _doc()
    (outside / "checkpoints" / cf.checkpoint_name(1)).write_bytes(data)
    target = outside if link_at == ".rove" else outside / "checkpoints"
    link = ws / link_at
    _rm(link)
    link.symlink_to(target)
    with pytest.raises(CheckpointRejected):
        read_checkpoint(ws, seq=1, step=0, sha256=_sha(data))


def test_rejects_fifo_without_hanging(ws):
    os.mkfifo(_ckpt_path(ws))                 # 不带 O_NONBLOCK 的话，open 会一直等写端
    with pytest.raises(CheckpointRejected, match="不是普通文件"):
        read_checkpoint(ws, seq=1, step=0, sha256="0" * 64)


def test_rejects_oversize(ws):
    data = _doc()
    _ckpt_path(ws).write_bytes(data)
    with pytest.raises(CheckpointRejected, match="超过上限"):
        read_checkpoint(ws, seq=1, step=0, sha256=_sha(data), max_bytes=len(data) - 1)


@pytest.mark.parametrize("seq, step, sha, match", [
    (1, 0, "0" * 64, "sha256"),
    (1, 5, None, "不一致"),                   # 事件说 step 5，文件里是 0
    (0, 0, None, "不合法"),
    ("../../worker.env", 0, None, "不合法"),  # seq 不是整数：文件名由 seq 算，不会拼出路径
])
def test_rejects_mismatch(ws, seq, step, sha, match):
    data = _doc()
    _ckpt_path(ws).write_bytes(data)
    with pytest.raises(CheckpointRejected, match=match):
        read_checkpoint(ws, seq=seq, step=step, sha256=sha or _sha(data))


def test_missing_file_is_rejected_not_raised(ws):
    with pytest.raises(CheckpointRejected):
        read_checkpoint(ws, seq=1, step=0, sha256="0" * 64)


# ---------- 恢复工作区 ----------

def _prev(tmp_path) -> tuple[Path, Path]:
    prev = tmp_path / "root" / "task" / "1"
    prev.mkdir(parents=True)
    (prev / "calc.py").write_text("changed by attempt 1\n")
    (prev / "leak").symlink_to(tmp_path / "worker.env")
    os.mkfifo(prev / "pipe")
    baseline_dir(prev).mkdir()
    (baseline_dir(prev) / "HEAD").write_text("ref: refs/heads/main\n")
    return prev, tmp_path / "root" / "task" / "2"


def test_restore_copies_workspace_and_baseline(tmp_path):
    (tmp_path / "worker.env").write_bytes(SECRET)
    prev, ws = _prev(tmp_path)
    assert restore_workspace(prev, ws)
    assert (ws / "calc.py").read_text() == "changed by attempt 1\n"
    assert (baseline_dir(ws) / "HEAD").exists()
    # 软链接拷成软链接，没有把 worker.env 的内容拷进工作区
    assert (ws / "leak").is_symlink() and os.readlink(ws / "leak") == str(tmp_path / "worker.env")
    assert not (ws / "pipe").exists()                     # FIFO 跳过，copytree 没有卡住也没有报错


def test_restore_without_previous_workspace_returns_false(tmp_path):
    prev, ws = tmp_path / "root" / "task" / "1", tmp_path / "root" / "task" / "2"
    assert not restore_workspace(prev, ws)
    assert not ws.exists()


def test_restore_rejects_symlinked_previous_workspace(tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere.git").mkdir()
    prev = tmp_path / "root" / "task" / "1"
    prev.parent.mkdir(parents=True)
    prev.symlink_to(tmp_path / "elsewhere")
    baseline_dir(prev).symlink_to(tmp_path / "elsewhere.git")
    assert not restore_workspace(prev, tmp_path / "root" / "task" / "2")


def test_restore_replaces_leftovers_of_same_attempt(tmp_path):
    (tmp_path / "worker.env").write_bytes(SECRET)
    prev, ws = _prev(tmp_path)
    ws.mkdir()
    (ws / "stale.txt").write_text("上次在这一步崩溃留下的")
    assert restore_workspace(prev, ws)
    assert not (ws / "stale.txt").exists()


# ---------- 写 resume 文件 ----------

def test_write_resume_file(ws):
    write_resume_file(ws, b'{"x": 1}')
    assert (ws / ".rove" / "resume.json").read_bytes() == b'{"x": 1}'


def test_write_resume_replaces_symlinked_file_without_touching_target(ws, tmp_path):
    (ws / ".rove" / "resume.json").symlink_to(tmp_path / "worker.env")
    write_resume_file(ws, b"{}")
    assert (tmp_path / "worker.env").read_bytes() == SECRET
    assert not (ws / ".rove" / "resume.json").is_symlink()


def test_write_resume_replaces_symlinked_dir(ws, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    _rm(ws / ".rove")
    (ws / ".rove").symlink_to(outside)
    write_resume_file(ws, b"{}")
    assert list(outside.iterdir()) == []                   # 没有写到工作区外面
    assert (ws / ".rove").is_dir() and not (ws / ".rove").is_symlink()


def _rm(path: Path) -> None:
    import shutil
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)
