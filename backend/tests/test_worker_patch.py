"""patch_worker 真的换到了每一个用数据库的 worker 模块（拆分后只换一处会让部分代码悄悄连开发库）。"""

from app.db import session as db_session
from app.worker import context, heartbeat, main, race, task, terminal
from tests.worker_patch import patch_worker


def test_session_factory_replaced_in_every_worker_module(monkeypatch):
    fake = object()
    patched = patch_worker(monkeypatch, "SessionLocal", fake)

    for mod in (main, task, race, heartbeat, context):
        assert mod.SessionLocal is fake, f"{mod.__name__} 还在用真的 SessionLocal"
    assert set(patched) >= {m.__name__ for m in (main, task, race, heartbeat, context)}
    assert db_session.SessionLocal is not fake, "只换 worker 模块里的名字，不动来源"


def test_append_event_replaced_in_emit_and_terminal(monkeypatch):
    fake = object()
    patch_worker(monkeypatch, "append_event", fake)
    assert context.append_event is fake and terminal.append_event is fake
