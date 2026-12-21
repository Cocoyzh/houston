"""S4-D3 RoveExecutor 的检查点链路：收检查点存库、重派时恢复工作区并以 --resume 启动。全部用 fake_rove。"""
import asyncio
import hashlib
import json
import sys
from pathlib import Path

from app.services.artifacts import ARTIFACT_FILES, ArtifactName, artifacts_dir
from app.services.checkpoints import Checkpoint
from app.worker.artifacts import snapshot_baseline
from app.worker.executors.rove import RoveExecutor
from tests.executors.test_rove_executor import FAKE_ROVE, TIMEOUT, make


class Store:
    """假的 save/load：记下存了什么，load 返回预置的检查点。"""

    def __init__(self, checkpoint: Checkpoint | None = None, *, accept=True, fail=False):
        self.saved: list[tuple[int, int, bytes, str]] = []
        self.checkpoint, self.accept, self.fail = checkpoint, accept, fail

    async def save(self, seq, step, data, sha256) -> bool:
        if self.fail:
            raise ConnectionError("db down")
        self.saved.append((seq, step, data, sha256))
        return self.accept

    async def load(self):
        return self.checkpoint


def _wire(ctx, store: Store) -> None:
    ctx.save_checkpoint, ctx.load_checkpoint = store.save, store.load


def _ckpt_events(rec):
    return [p for t, _, p in rec.events if t == "checkpoint"]


# ---------- 收检查点 ----------

async def test_checkpoints_are_read_verified_and_saved(tmp_path):
    ex, ctx, rec, ws = make(tmp_path, "ckpt")
    store = Store()
    _wire(ctx, store)
    result = await asyncio.wait_for(ex.run(ctx), TIMEOUT)

    assert result.success
    assert [(seq, step) for seq, step, _, _ in store.saved] == [(1, 0), (2, 1)]   # 第 3 份 sha 不符，没存
    seq, _, data, sha = store.saved[1]
    assert data == (ws / ".rove/checkpoints/ckpt-000002.json").read_bytes()
    assert sha == hashlib.sha256(data).hexdigest()
    assert json.loads(data)["messages"][0]["content"] == ctx.prompt
    events = _ckpt_events(rec)
    assert [e["stored"] for e in events] == [True, True, False]
    assert "sha256" in events[2]["not_stored_reason"]


async def test_fenced_out_or_db_error_does_not_fail_the_task(tmp_path):
    for store in (Store(accept=False), Store(fail=True)):
        ex, ctx, rec, ws = make(tmp_path, "ckpt")
        _wire(ctx, store)
        assert (await asyncio.wait_for(ex.run(ctx), TIMEOUT)).success
        assert not any(e["stored"] for e in _ckpt_events(rec))


async def test_without_callbacks_checkpoint_events_still_flow(tmp_path):
    ex, ctx, rec, _ = make(tmp_path, "ckpt")                 # 没接 save/load（老的调用方）
    assert (await asyncio.wait_for(ex.run(ctx), TIMEOUT)).success
    assert [e["not_stored_reason"] for e in _ckpt_events(rec)] == ["未启用"] * 3


# ---------- 恢复 ----------

def _checkpoint(attempt=1, seq=5, step=2) -> Checkpoint:
    data = json.dumps({"format": 1, "seq": seq, "step": step,
                       "messages": [{"role": "user", "content": "修一下 bug"}]}, ensure_ascii=False).encode()
    return Checkpoint(attempt=attempt, seq=seq, step=step, data=data, sha256=hashlib.sha256(data).hexdigest())


async def _attempt_one(ws: Path) -> None:
    """模拟 attempt 1：原始代码拍了基线，Agent 改了 calc.py，然后 worker 被杀。"""
    prev = ws.with_name("1")
    prev.mkdir(parents=True)
    (prev / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    await snapshot_baseline(prev)
    (prev / "calc.py").write_text("def add(a, b):\n    return a + b\n")


def _probe(ws: Path) -> dict:
    return json.loads((ws / "probe.json").read_text())


async def test_resume_reuses_previous_workspace(tmp_path):
    ex, ctx, rec, ws = make(tmp_path, "probe")              # make 里 attempt=2
    await _attempt_one(ws)
    cp = _checkpoint()
    _wire(ctx, Store(cp))
    assert (await asyncio.wait_for(ex.run(ctx), TIMEOUT)).success

    probe = _probe(ws)
    assert probe["argv"][-2:] == ["--resume", ".rove/resume.json"]
    assert probe["prompt"] == ""                             # stdin 直接关了，没写 prompt
    resume = json.loads((ws / ".rove/resume.json").read_text())
    assert resume == {"checkpoint": json.loads(cp.data), "from_attempt": 1, "workspace_reset": False}
    assert "return a + b" in (ws / "calc.py").read_text()   # attempt 1 的改动还在
    # 基线也是拷过来的：patch 相对原始代码，包含 attempt 1 的改动
    patch = (artifacts_dir(ws) / ARTIFACT_FILES[ArtifactName.PATCH]).read_text()
    assert "-    return a - b" in patch and "+    return a + b" in patch
    assert any("工作区沿用" in m for t, m, _ in rec.events if t == "log")


async def test_resume_falls_back_to_fresh_workspace(tmp_path):
    """上一个 attempt 在别的机器上跑的：目录不存在，重新准备工作区，并告诉 Rove 工作区被重置了。"""
    ex, ctx, rec, ws = make(tmp_path, "probe")
    _wire(ctx, Store(_checkpoint()))
    assert (await asyncio.wait_for(ex.run(ctx), TIMEOUT)).success
    assert json.loads((ws / ".rove/resume.json").read_text())["workspace_reset"] is True
    assert _probe(ws)["argv"][-2:] == ["--resume", ".rove/resume.json"]


async def test_resume_uses_the_checkpoints_attempt_not_the_previous_one(tmp_path):
    """attempt 3 恢复 attempt 1 的检查点（attempt 2 没写就挂了）：拷的是 1 的目录，消息和文件才对得上。"""
    ex = RoveExecutor(command=[sys.executable, str(FAKE_ROVE), "probe"], workspace_root=tmp_path)
    _, ctx, _, ws2 = make(tmp_path, "probe")
    ctx.attempt = 3
    ws3 = ws2.with_name("3")
    await _attempt_one(ws2)                                  # 建出 <task>/1
    ws2.mkdir()
    (ws2 / "calc.py").write_text("attempt 2 的半截改动\n")
    _wire(ctx, Store(_checkpoint(attempt=1)))
    assert (await asyncio.wait_for(ex.run(ctx), TIMEOUT)).success
    assert "return a + b" in (ws3 / "calc.py").read_text()


async def test_no_checkpoint_runs_from_scratch(tmp_path):
    ex, ctx, _, ws = make(tmp_path, "probe")
    _wire(ctx, Store(None))
    assert (await asyncio.wait_for(ex.run(ctx), TIMEOUT)).success
    probe = _probe(ws)
    assert "--resume" not in probe["argv"] and probe["prompt"] == ctx.prompt
    assert not (ws / ".rove/resume.json").exists()
