"""2026-09-07 S4: _session_end_memory_extract 触发守卫测试。

背景: on_session_end 此前全仓零调用(WS 断连路径未接线), 真实会话
平均 1.6~3.7 轮 vs 间隔提取每 8 轮 → 自动提取管线全场景空转
(生产全库仅触发 3 次、office 106 会话 0 记忆)。
接线后守卫: 距上次间隔提取的尾部轮次 ≥ 2 才提取。

2026-10-26 A1: 补幂等守卫 —— 生产取证(10-25 sess 42693)显示 WS 断连
重连期间同一会话 46 分钟触发 7 次全量提取、落库 78 条近重复记忆。
新增两道守卫: ① 距上次提取无新增 ≥2 个 user 轮次 → 跳过;
② 距上次提取 < extract_cooldown_minutes(默认 30) → 跳过。
"""
from __future__ import annotations

import asyncio

import pytest

import private_agent.main as main_mod


class _FakeConn:
    """模拟 asyncpg conn(session 行 / max_turn / 上次提取标记 三个查询点)。

    A1 之后 fetchrow 被调用两次: 先查 sessions 行, 再查最近一次
    memory_extracted 事件。按 query 内容分发, 保持旧测试零改动。
    """

    def __init__(
        self,
        session_row: dict | None,
        max_turn: int,
        last_extract: dict | None = None,
    ) -> None:
        self._session_row = session_row
        self._max_turn = max_turn
        # {"turn": int, "age_sec": float} —— None 表示该会话从未提取过
        self._last_extract = last_extract

    async def fetchrow(self, query: str, *args):
        if "memory_extracted" in query:
            return self._last_extract
        return self._session_row

    async def fetchval(self, query: str, *args):
        return self._max_turn


class _SpyManager:
    """记录 on_session_end 调用的假 MemoryManager。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def on_session_end(self, **kwargs) -> list:
        self.calls.append(kwargs)
        return []


@pytest.fixture
def spy_mgr(monkeypatch: pytest.MonkeyPatch) -> _SpyManager:
    spy = _SpyManager()

    async def _fake_cfg():
        return {"memory": {"extract_interval_turns": 8}}

    monkeypatch.setattr(main_mod, "_load_cfg_with_runtime", _fake_cfg)
    monkeypatch.setattr(main_mod, "_build_memory_manager", lambda c, cfg: spy)
    return spy


def test_extracts_when_tail_ge2(spy_mgr: _SpyManager):
    """max_turn=10, interval=8 → 尾部 2 轮未提取 → 触发, scope 正确传递。"""
    conn = _FakeConn(
        {"memory_enabled": True, "locked_skill_name": "office"}, max_turn=10
    )
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=1))
    assert len(spy_mgr.calls) == 1
    call = spy_mgr.calls[0]
    assert call["session_id"] == 1
    assert call["current_turn"] == 10
    assert call["scope"] == "office"


def test_skips_when_tail_lt2(spy_mgr: _SpyManager):
    """max_turn=9 → 尾部 1 轮 → 跳过(几乎无新内容)。"""
    conn = _FakeConn(
        {"memory_enabled": True, "locked_skill_name": "office"}, max_turn=9
    )
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=1))
    assert spy_mgr.calls == []


def test_skips_when_just_extracted(spy_mgr: _SpyManager):
    """max_turn=16 → 刚在 16 轮间隔提取过(尾部 0) → 跳过。"""
    conn = _FakeConn(
        {"memory_enabled": True, "locked_skill_name": "office"}, max_turn=16
    )
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=1))
    assert spy_mgr.calls == []


def test_skips_one_turn_session(spy_mgr: _SpyManager):
    """max_turn=1(office 主体形态的 1 轮短会话) → 跳过, 控制 LLM 成本。"""
    conn = _FakeConn(
        {"memory_enabled": True, "locked_skill_name": "office"}, max_turn=1
    )
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=1))
    assert spy_mgr.calls == []


def test_skips_short_session_with_content(spy_mgr: _SpyManager):
    """max_turn=3(< interval, 尾部 3) → 触发(短会话的核心路径)。"""
    conn = _FakeConn(
        {"memory_enabled": True, "locked_skill_name": "frontend_design"},
        max_turn=3,
    )
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=2))
    assert len(spy_mgr.calls) == 1
    assert spy_mgr.calls[0]["scope"] == "frontend_design"


def test_skips_when_memory_disabled(spy_mgr: _SpyManager):
    """会话级记忆开关关闭 → 跳过(V1.1-3.5 语义保持)。"""
    conn = _FakeConn(
        {"memory_enabled": False, "locked_skill_name": "office"}, max_turn=10
    )
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=1))
    assert spy_mgr.calls == []


def test_skips_when_session_missing(spy_mgr: _SpyManager):
    """会话行不存在 → 静默跳过(防御)。"""
    conn = _FakeConn(None, max_turn=10)
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=999))
    assert spy_mgr.calls == []


def test_failure_is_silent(spy_mgr: _SpyManager, monkeypatch: pytest.MonkeyPatch):
    """提取内部异常 → 静默(记日志), 不冒泡打断连主流程。"""
    async def _boom():
        raise RuntimeError("cfg load failed")

    monkeypatch.setattr(main_mod, "_load_cfg_with_runtime", _boom)
    conn = _FakeConn(
        {"memory_enabled": True, "locked_skill_name": "office"}, max_turn=10
    )
    # 不抛异常即通过
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=1))


# ── 2026-10-26 A1: 断连补提取幂等守卫 ──────────────────────────────────


def test_skips_when_no_new_user_turns_since_last_extract(
    spy_mgr: _SpyManager,
):
    """A1 核心: 上次提取在 turn=10, 本次 max_turn=11(尾部仅 1 轮新内容)
    → 跳过。这是 10-25 重复提取风暴的直接防线(断连重连时 max_turn 未变,
    旧守卫 `max_turn % 8 < 2` 恒为假 → 每次断连都全量提取)。"""
    conn = _FakeConn(
        {"memory_enabled": True, "locked_skill_name": "office"},
        max_turn=11,
        last_extract={"turn": 10, "age_sec": 3600.0},
    )
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=1))
    assert spy_mgr.calls == []


def test_skips_when_same_turn_after_disconnect(spy_mgr: _SpyManager):
    """A1 断连重连原场景: max_turn 与上次提取相同(轮次未推进) → 跳过。"""
    conn = _FakeConn(
        {"memory_enabled": True, "locked_skill_name": "office"},
        max_turn=4,
        last_extract={"turn": 4, "age_sec": 180.0},
    )
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=1))
    assert spy_mgr.calls == []


def test_skips_when_within_cooldown(spy_mgr: _SpyManager):
    """A1 时间守卫: 虽有 2 个新轮次, 但距上次提取仅 5 分钟(<30min 冷却)
    → 跳过, 避免短时间重复提取同一段对话。"""
    conn = _FakeConn(
        {"memory_enabled": True, "locked_skill_name": "office"},
        max_turn=12,
        last_extract={"turn": 10, "age_sec": 300.0},
    )
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=1))
    assert spy_mgr.calls == []


def test_extracts_when_new_turns_and_cooldown_passed(
    spy_mgr: _SpyManager,
):
    """A1 放行路径: 2 个新轮次 + 距上次提取 36 分钟 → 正常触发。"""
    conn = _FakeConn(
        {"memory_enabled": True, "locked_skill_name": "office"},
        max_turn=12,
        last_extract={"turn": 10, "age_sec": 2160.0},
    )
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=1))
    assert len(spy_mgr.calls) == 1
    assert spy_mgr.calls[0]["current_turn"] == 12


def test_cooldown_configurable(spy_mgr: _SpyManager, monkeypatch: pytest.MonkeyPatch):
    """A1 冷却期可配置: extract_cooldown_minutes=1 时 5 分钟应放行。"""
    async def _fake_cfg():
        return {
            "memory": {
                "extract_interval_turns": 8,
                "extract_cooldown_minutes": 1,
            }
        }

    monkeypatch.setattr(main_mod, "_load_cfg_with_runtime", _fake_cfg)
    conn = _FakeConn(
        {"memory_enabled": True, "locked_skill_name": "office"},
        max_turn=12,
        last_extract={"turn": 10, "age_sec": 300.0},
    )
    asyncio.run(main_mod._session_end_memory_extract(conn, session_id=1))
    assert len(spy_mgr.calls) == 1
