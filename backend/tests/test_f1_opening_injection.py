"""F-1 修复验证：开场记忆注入(2026-10-12)。

**根因**：`ensure_initial` 在 Frozen Zone 已存在时直接 return，把"跳过重复
INSERT frozen"错误等同于"跳过全部初始化" → `_inject_memories` /
`_inject_lessons` / `_inject_auto_retrieve_kb` 三者全部被跳过。

**生产后果**：`context_injected.source='stable_memory'` 事件
**自 2026-09-30 起完全消失**（最后出现 session 105 @09-30 14:10），
10-01 之后所有会话均为 0 次 —— 开场记忆注入、全局画像、场景经验注入
全部失效，模型视野里只剩每轮召回。

**修复**：拆分幂等粒度 —— frozen 已存在时仅跳过 `build_initial`，
三个注入方法仍执行，各自负责幂等。

本测试锁定三条：
1. **修复生效**：frozen 已存在时，注入仍发生
2. **幂等不破**：同一 session 二次调用 `ensure_initial`，不重复注入
3. **零回归**：新会话（frozen 不存在）行为与修复前一致
"""
from __future__ import annotations

import pytest

from private_agent.core.context_manager import ContextManager
from private_agent.memory.memories_repo import Memory


class _FakeConn:
    """最小 fake: 支持 ensure_initial 路径用到的查询 + 模拟 stable 区状态。"""

    def __init__(self, has_frozen: bool, frozen_content: str = "SYSTEM") -> None:
        self.has_frozen = has_frozen
        self.frozen_content = frozen_content
        self.inserted_stable: list[str] = []
        # 模拟 DB 中已存在的 stable 记忆块(幂等判据)
        self.db_stable_blocks: set[str] = set()

    async def fetchrow(self, sql: str, *args):
        s = (sql or "").strip()
        if "zone='frozen'" in s or "zone = 'frozen'" in s:
            if self.has_frozen:
                return {"content": self.frozen_content}
            return None
        if "SELECT frozen_hash" in s:
            return {"frozen_hash": None}  # 跳过 hash 校验
        # _stable_block_exists: 查 DB 中 stable 区是否已有该标记块
        if "zone = 'stable'" in s and "content LIKE" in s:
            marker = args[1] if len(args) > 1 else ""
            return {"x": 1} if marker in self.db_stable_blocks else None
        return None

    async def fetchval(self, sql: str, *args):
        s = (sql or "").strip()
        if "frozen_hash" in s:
            return None
        if "INSERT INTO messages" in s:
            self.inserted_stable.append(s)
            # 真实 DB 会存下这条; 记忆注入的块以 [User Memories] 开头
            content = args[3] if len(args) > 3 else ""
            if "[User Memories]" in content:
                self.db_stable_blocks.add("[User Memories]")
            if "[历史经验]" in content:
                self.db_stable_blocks.add("[历史经验]")
            return 90000 + len(self.inserted_stable)
        return None

    async def execute(self, sql: str, *args):
        return None


class _FakeMemoryManager:
    """记录 load_user_memories / aggregate_profile 被调用的次数。"""

    def __init__(self, memories: list[Memory] | None = None) -> None:
        self.load_calls = 0
        self._mems = memories or [
            Memory(id=1, type="fact", content="用户是工行苏州分行员工",
                   importance=0.9, scope="office"),
        ]

    async def load_user_memories(self, user_id=1, limit=None, scope=None):
        self.load_calls += 1
        return list(self._mems)

    async def aggregate_profile(self, user_id=1, refresh_interval_hours=24.0):
        return {"collaboration_prefs": "结论先行", "communication_style": "中文"}

    @staticmethod
    def format_profile_for_stable(profile):
        if not profile:
            return None
        return "[User Profile]\n协作偏好: " + str(profile.get("collaboration_prefs"))

    @staticmethod
    def format_memories_for_stable(memories, max_item_chars=None):
        lines = ["[User Memories]"]
        for m in memories:
            lines.append(f"[{m.type}] {m.content}")
        return "\n".join(lines)


def _cm(conn, has_frozen: bool, mgr) -> ContextManager:
    return ContextManager(
        session_id=6180,
        system_prompt="SYSTEM",
        tools=[],
        memory_manager=mgr,
        cfg={},
        scene="office",
        evolution_repo=None,
    )


def _run(coro):
    import asyncio
    return asyncio.run(coro)


class TestF1InjectionHappens:
    """核心回归：修复前此处是 0 次调用。"""

    def test_injection_runs_when_frozen_exists(self):
        """🔴 主判据：Frozen Zone 已存在时，记忆注入仍必须执行。"""
        conn = _FakeConn(has_frozen=True)
        mgr = _FakeMemoryManager()
        _run(_cm(conn, True, mgr).ensure_initial(conn))
        assert mgr.load_calls == 1, (
            "修复前 frozen 存在时 load_user_memories 被调用 0 次"
            "(stable_memory 事件自 09-30 起消失的根因)"
        )

    def test_stable_zone_receives_memory_block(self):
        """注入后 Stable Zone 必须真的有画像块 + 记忆块。

        注意: `memories_text` 由 `blocks` 拼接而成, 顺序是
        `[User Profile]` 在前、`[User Memories]` 在后(见 _inject_memories
        中 blocks 的 append 顺序), 故整块内容以 `[User Profile]` 开头。
        """
        conn = _FakeConn(has_frozen=True)
        mgr = _FakeMemoryManager()
        cm = _cm(conn, True, mgr)
        _run(cm.ensure_initial(conn))
        contents = [m.get("content", "") for m in cm.stable_zone.messages]
        assert len(contents) == 1, f"应注入 1 条 stable 消息, 实际 {len(contents)}"
        text = contents[0]
        assert "[User Memories]" in text, f"应含记忆块, 实际={text[:80]}"
        assert "[User Profile]" in text, f"应含画像块, 实际={text[:80]}"

    def test_new_session_unaffected(self):
        """新会话(frozen 不存在)行为与修复前一致：正常注入。"""
        conn = _FakeConn(has_frozen=False)
        mgr = _FakeMemoryManager()
        cm = _cm(conn, False, mgr)
        _run(cm.ensure_initial(conn))
        assert mgr.load_calls == 1
        assert any(
            "[User Memories]" in m.get("content", "")
            for m in cm.stable_zone.messages
        )


class TestF1Idempotency:
    """幂等：修复让注入更频繁，必须确保不重复注入。"""

    def test_second_call_skips_via_db_guard(self):
        """🔴 核心保证: 多次 ensure_initial 后, stable 区记忆块**只 INSERT 一次**。

        这正是 `ensure_initial` 开头置空 `stable_zone` 后, 内存守卫失效的场景;
        幂等必须靠 DB 层判据(`_stable_block_exists`)。
        """
        conn = _FakeConn(has_frozen=True)
        mgr = _FakeMemoryManager()
        for _ in range(3):  # 模拟三轮 user_message
            cm = _cm(conn, True, mgr)
            _run(cm.ensure_initial(conn))

        assert len(conn.inserted_stable) == 1, (
            f"三轮对话只应 INSERT 1 条 stable 记忆行, 实际 "
            f"{len(conn.inserted_stable)} 条 —— 会随轮次累积撑爆上下文"
        )

    def test_guard_is_db_based_not_memory(self):
        """守卫必须查 DB: 内存 stable 被置空后仍能识别已注入。"""
        conn = _FakeConn(has_frozen=True)
        mgr = _FakeMemoryManager()
        cm = _cm(conn, True, mgr)
        _run(cm.ensure_initial(conn))
        assert conn.db_stable_blocks == {"[User Memories]"}

        # 模拟 ensure_internal 开头置空内存
        cm.stable_zone.messages = []
        _run(cm._inject_memories(conn))
        assert len(conn.inserted_stable) == 1, "DB 守卫应拦住第二次注入"

    def test_has_stable_block_helper(self):
        """`_has_stable_block` 内存判据(包含匹配, 供调试/复用)。"""
        cm = ContextManager(session_id=1, system_prompt="s", tools=[])
        assert cm._has_stable_block("[User Memories]") is False
        # 真实形态: `[User Profile]` 在前、`[User Memories]` 在后
        cm.stable_zone.messages = [
            {"role": "user",
             "content": "[User Profile]\n协作偏好: x\n\n[User Memories]\n[fact] y"}
        ]
        assert cm._has_stable_block("[User Memories]") is True, (
            "必须用包含匹配 —— 记忆块并非以 [User Memories] 开头"
        )
        assert cm._has_stable_block("[历史经验]") is False
        assert cm._has_stable_block("") is False

    def test_has_stable_block_helper(self):
        """`_has_stable_block` 判据正确（包含匹配, 非前缀匹配）。"""
        cm = ContextManager(session_id=1, system_prompt="s", tools=[])
        assert cm._has_stable_block("[User Memories]") is False
        # 真实形态: `[User Profile]` 在前、`[User Memories]` 在后
        cm.stable_zone.messages = [
            {"role": "user",
             "content": "[User Profile]\n协作偏好: x\n\n[User Memories]\n[fact] y"}
        ]
        assert cm._has_stable_block("[User Memories]") is True, (
            "必须用包含匹配 —— 记忆块并非以 [User Memories] 开头"
        )
        assert cm._has_stable_block("[历史经验]") is False
        assert cm._has_stable_block("") is False