"""测试里替换 worker 的依赖（数据库工厂 SessionLocal、append_event 等）。

S5-D3 起 worker 拆成了多个模块（main / task / race / heartbeat / terminal / context）。
每个模块写 `from app.db.session import SessionLocal` 时，都在自己身上绑定了一个叫 SessionLocal 的名字；
monkeypatch.setattr(某个模块, "SessionLocal", 测试库) 只改那一个模块里的名字，其余模块照旧用开发库，
测试还能跑通，测的却不是你以为的东西。

所以这里把 app.worker 下所有带这个名字的模块一次换完：效果和拆分前"只换 main 一处"一样，
以后新加模块也不会漏。对比：monkeypatch.setitem(EXECUTORS, ...) 改的是同一个字典的内容，不受拆分影响。
"""

import importlib
import pkgutil

import pytest

import app.worker


def _worker_modules():
    for info in pkgutil.walk_packages(app.worker.__path__, "app.worker."):
        yield importlib.import_module(info.name)


def patch_worker(monkeypatch: pytest.MonkeyPatch, name: str, value) -> list[str]:
    """在 app.worker 下所有绑定了 name 的模块里，把它换成 value。返回换掉的模块名。"""
    found = {mod.__name__: getattr(mod, name) for mod in _worker_modules() if hasattr(mod, name)}
    assert found, f"app.worker 下没有模块用到 {name}"
    # 各模块里的 name 必须是同一个对象，否则说明有同名但不同的东西，一起换会换错
    assert len({id(v) for v in found.values()}) == 1, f"{name} 在这些模块里不是同一个对象：{sorted(found)}"
    for mod_name in found:
        monkeypatch.setattr(importlib.import_module(mod_name), name, value)
    return sorted(found)
