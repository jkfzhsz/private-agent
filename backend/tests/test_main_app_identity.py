"""`-m` 启动下的 app 身份归一(2026-12-03)。

背景: `python -m private_agent.main` 让模块以 `__main__` 身份执行,
sys.modules 里没有 `private_agent.main`; 任何 `from private_agent.main
import app` 都会重新执行文件、造出第二个空白 app, 其 `state` 恒空。
表现: `/admin/metrics/summary` 永远返回"(指标采集器未启动)"; 监控工具报
"metrics collector not initialized" —— 而采集任务其实在正常运行。

最小复现: backend/logs/mtest/pkg/mod.py (以 -m 运行, 观察对象不同)。
"""
from __future__ import annotations

import sys
import types


def test_get_app_returns_running_instance_when_main_matches(monkeypatch):
    """`__main__` 就是本模块时, 必须返回它身上的 app(即真正在跑的那个)。"""
    import private_agent.main as m

    fake_main = types.ModuleType("__main__")
    fake_main.__file__ = m.__file__
    fake_main.app = types.SimpleNamespace(name="running")
    monkeypatch.setitem(sys.modules, "__main__", fake_main)

    assert m.get_app() is fake_main.app


def test_get_app_falls_back_to_module_app_otherwise(monkeypatch):
    """`__main__` 是别的程序(pytest / 其它入口)时, 回退本模块的 app。"""
    import private_agent.main as m

    fake_main = types.ModuleType("__main__")
    fake_main.__file__ = "C:/some/other/entrypoint.py"
    fake_main.app = types.SimpleNamespace(name="wrong")
    monkeypatch.setitem(sys.modules, "__main__", fake_main)

    assert m.get_app() is m.app


def test_main_module_registers_alias_when_run_as_main():
    """`-m` 启动时必须把自身登记到 `private_agent.main` 名下。

    这条断言的是**源码里的归一语句存在**: 我们无法在 pytest 进程里真的用
    `-m` 启动本模块(会触发 run_sidecar 占用端口), 但可以确认关键语句就在
    模块顶层、且以 `__name__ == "__main__"` 为条件 —— 一旦被删掉,
    `from private_agent.main import app` 就会重新造 app, 本测试立即红。
    """
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "private_agent" / "main.py"
    text = src.read_text(encoding="utf-8")
    assert 'sys.modules.setdefault("private_agent.main"' in text, (
        "缺少模块身份归一语句: `-m` 启动下会重复执行 main.py 造出空白 app"
    )
