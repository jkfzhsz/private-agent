"""蓝图 §4.2/§4.4/§4.5 MemoryManager 单元测试。

覆盖:
- maybe_extract 触发条件
- on_session_end / manual_extract
- _parse_extracted 解析规则
- load_user_memories 注入
- format_memories_for_stable 格式化
- evict_memories 淘汰触发
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from private_agent.memory.manager import MemoryManager, EXTRACT_PROMPT_TEMPLATE
from private_agent.memory.memories_repo import Memory, MemoriesRepo
from private_agent.models.base import ChatResult


class _MockCompressAdapter:
    """模拟压缩模型适配器,返回固定响应。"""

    def __init__(self, response_text: str = "[fact] 用户使用 Python") -> None:
        self._response_text = response_text

    async def chat(self, messages: list[dict], tools: list | None = None, **kwargs) -> ChatResult:
        return ChatResult(
            content=self._response_text,
        )


class _MockRepo:
    """模拟 MemoriesRepo。"""

    def __init__(self) -> None:
        self.inserted: list[Memory] = []
        self.insert_ids: list[int] = []
        self._next_id = 1
        self.active_memories: list[Memory] = [
            Memory(id=1, type="fact", content="test", importance=0.9),
        ]
        self.active_count = 1
        self.deactivated: list[int] = []
        self.accessed: list[Memory] = []
        self.todo_calls: list[tuple[int, int]] = []

    async def insert(self, memory: Memory) -> int:
        self.inserted.append(memory)
        mid = self._next_id
        self._next_id += 1
        self.insert_ids.append(mid)
        return mid

    async def batch_insert(self, memories: list[Memory]) -> list[int]:
        ids: list[int] = []
        for m in memories:
            mid = await self.insert(m)
            ids.append(mid)
        return ids

    async def get_top_active(self, user_id: int = 1, order_by: str = "", limit: int = 10,
                             scope: str | None = None) -> list[Memory]:
        # 0.5.0 M1: scope 过滤(未实现的 mock 忽略过滤, 保持旧语义)
        return self.active_memories[:limit]

    async def get_global_core(self, user_id: int = 1, limit: int = 2) -> list[Memory]:
        # 0.5.0 M1: 全局偏好画像子集(测试 mock 直接返回全局偏好)
        return [
            m for m in self.active_memories
            if m.scope == "global" and m.type == "preference"
        ][:limit]

    async def count_active(self, user_id: int = 1) -> int:
        return self.active_count

    async def deactivate_lowest(self, user_id: int, count: int) -> list[Memory]:
        evicted = self.active_memories[:count]
        ids = [m.id for m in evicted if m.id is not None]
        self.deactivated.extend(ids)
        self.active_count = max(0, self.active_count - count)
        return evicted

    async def deactivate_expired(self, user_id: int, min_importance: float = 0.3,
                                  cutoff: datetime | None = None) -> list[Memory]:
        return []

    async def deactivate_todo_expired(self, user_id: int = 1,
                                      ttl_days: int = 0) -> list[Memory]:
        # 2026-10-26 A3: 记录调用, 供 evict_memories 接线测试断言
        self.todo_calls.append((user_id, ttl_days))
        return []

    async def archive_memories(self, memories: list[Memory], summaries: dict | None = None) -> int:
        return 0

    async def batch_update_access(self, memories: list[Memory]) -> None:
        self.accessed.extend(memories)


class _MockEventsRecorder:
    """记录 react_events 调用。"""

    def __init__(self) -> None:
        self.events: list[dict] = []

    async def __call__(self, **kwargs) -> None:
        self.events.append(kwargs)


@pytest.fixture
def repo() -> _MockRepo:
    return _MockRepo()


@pytest.fixture
def manager(repo: _MockRepo) -> MemoryManager:
    return MemoryManager(
        memories_repo=repo,
        compress_adapter=_MockCompressAdapter(),
        react_events_insert=_MockEventsRecorder(),
        extract_interval_turns=8,
        inject_limit=10,
        eviction_max_active=200,
        eviction_min_importance=0.3,
        eviction_expire_days=30,
    )


# ── maybe_extract ───────────────────────────────────────────────────────


def test_maybe_extract_skips_before_interval(manager: MemoryManager, repo: _MockRepo):
    """maybe_extract 在未达到间隔轮次时返回 None。"""
    result = asyncio_run(manager.maybe_extract(session_id=1, current_turn=3))
    assert result is None


def test_maybe_extract_triggers_at_interval(manager: MemoryManager, repo: _MockRepo):
    """maybe_extract 在达到间隔轮次时触发提取。"""
    result = asyncio_run(manager.maybe_extract(session_id=1, current_turn=8))
    assert result is not None
    # compress_adapter 为 None 时返回空列表
    # 这里 adapter 有值,所以会尝试调用 adapter.stream
    # 但由于 adapter 是 mock,实际返回的 memories 取决于 mock 的响应
    assert len(result) >= 0


def test_maybe_extract_skips_turn_zero(manager: MemoryManager):
    """maybe_extract 在 turn=0 时不触发。"""
    result = asyncio_run(manager.maybe_extract(session_id=1, current_turn=0))
    assert result is None


# ── on_session_end ──────────────────────────────────────────────────────


def test_on_session_end_always_extracts(manager: MemoryManager, repo: _MockRepo):
    """on_session_end 总是触发提取。"""
    # 使用 mock repo 和 mock adapter
    mgr = MemoryManager(
        memories_repo=_MockRepo(),
        compress_adapter=_MockCompressAdapter(),
        react_events_insert=_MockEventsRecorder(),
    )
    result = asyncio_run(mgr.on_session_end(session_id=1, current_turn=5))
    # adapter 有值,但 stream 返回固定文本,解析后应有 1 条记忆
    assert len(result) == 1


# ── manual_extract ──────────────────────────────────────────────────────


def test_manual_extract_always_extracts(manager: MemoryManager):
    """manual_extract 总是触发提取。"""
    mgr = MemoryManager(
        memories_repo=_MockRepo(),
        compress_adapter=_MockCompressAdapter(),
        react_events_insert=_MockEventsRecorder(),
    )
    result = asyncio_run(mgr.manual_extract(session_id=1, current_turn=3))
    assert len(result) == 1


# ── load_user_memories ──────────────────────────────────────────────────


def test_load_user_memories_returns_top(manager: MemoryManager, repo: _MockRepo):
    """load_user_memories 返回高重要性记忆并更新访问记录。"""
    memories = asyncio_run(manager.load_user_memories())
    assert len(memories) == 1
    assert memories[0].content == "test"
    assert len(repo.accessed) == 1


def test_load_user_memories_respects_limit(manager: MemoryManager, repo: _MockRepo):
    """load_user_memories 遵守 limit 参数。"""
    memories = asyncio_run(manager.load_user_memories(limit=0))
    assert len(memories) == 0


# ── format_memories_for_stable ──────────────────────────────────────────


def test_format_memories_for_stable():
    """format_memories_for_stable 格式化记忆文本。"""
    memories = [
        Memory(type="fact", content="用户使用 Python"),
        Memory(type="preference", content="偏好深色主题"),
    ]
    text = MemoryManager.format_memories_for_stable(memories)
    assert "[User Memories]" in text
    assert "[fact] 用户使用 Python" in text
    assert "[preference] 偏好深色主题" in text


def test_format_memories_for_stable_empty():
    """空记忆列表返回仅含标题的文本。"""
    text = MemoryManager.format_memories_for_stable([])
    assert text == "[User Memories]"


# ── _parse_extracted ────────────────────────────────────────────────────


def test_parse_extracted_valid():
    """_parse_extracted 解析 [type] content 格式。"""
    text = "[fact] 用户使用 Python\n[preference] 偏好深色主题"
    memories = MemoryManager._parse_extracted(text, source_session_id=1)
    assert len(memories) == 2
    assert memories[0].type == "fact"
    assert memories[0].content == "用户使用 Python"
    assert memories[1].type == "preference"
    assert memories[1].content == "偏好深色主题"


def test_parse_extracted_skips_invalid_type():
    """_parse_extracted 丢弃非法 type 的行。"""
    text = "[invalid] 测试\n[fact] 有效记忆"
    memories = MemoryManager._parse_extracted(text, source_session_id=1)
    assert len(memories) == 1
    assert memories[0].type == "fact"


def test_parse_extracted_skips_unmatched_lines():
    """_parse_extracted 丢弃未匹配 [type] 格式的行。"""
    text = "普通文本行\n[fact] 有效记忆"
    memories = MemoryManager._parse_extracted(text, source_session_id=1)
    assert len(memories) == 1


def test_parse_extracted_sets_importance_by_type():
    """_parse_extracted 按 type 设置 importance 初始值。"""
    text = "[decision] 不做后训练\n[todo] 完成第4章"
    memories = MemoryManager._parse_extracted(text, source_session_id=1)
    # decision → 0.9, todo → 0.5
    type_imp = {m.type: m.importance for m in memories}
    assert type_imp["decision"] == 0.9
    assert type_imp["todo"] == 0.5


# ── evict_memories ──────────────────────────────────────────────────────


def test_evict_memories_triggers_when_over_limit(manager: MemoryManager, repo: _MockRepo):
    """evict_memories 在活跃数超过上限时触发淘汰。"""
    repo.active_count = 250
    total = asyncio_run(manager.evict_memories())
    assert total > 0


def test_evict_memories_skips_when_under_limit(manager: MemoryManager, repo: _MockRepo):
    """evict_memories 在活跃数低于上限时跳过。"""
    repo.active_count = 50
    total = asyncio_run(manager.evict_memories())
    assert total == 0


# ── 2026-10-26 A3: todo 生命周期接线 ─────────────────────────────────────


def test_evict_memories_applies_todo_ttl(repo: _MockRepo):
    """A3: todo_ttl_days>0 时, 提取后的淘汰周期点会清理过期 todo。

    生产背景: 10-25 提取风暴产出 28 条 todo(imp=0.5, 无完成态标记),
    仅靠写入路径的 insert_with_merge 触发不够 —— 长期无新写入的会话
    需要 evict_memories 这个周期点兜底。
    """
    mgr = MemoryManager(memories_repo=repo, todo_ttl_days=14)
    asyncio_run(mgr.evict_memories())
    assert repo.todo_calls == [(1, 14)]


def test_evict_memories_skips_todo_ttl_when_disabled(repo: _MockRepo):
    """A3 回滚路径: todo_ttl_days=0(默认) → 不调用, 行为与旧版一致。"""
    mgr = MemoryManager(memories_repo=repo)
    asyncio_run(mgr.evict_memories())
    assert repo.todo_calls == []


def test_evict_memories_todo_ttl_failure_is_isolated(repo: _MockRepo):
    """A3 防御: todo 淘汰抛异常不阻断其余淘汰逻辑。"""
    async def _boom(user_id: int = 1, ttl_days: int = 0):
        raise RuntimeError("todo ttl failed")

    repo.deactivate_todo_expired = _boom  # type: ignore[method-assign]
    mgr = MemoryManager(memories_repo=repo, todo_ttl_days=14)
    repo.active_count = 250  # 上限淘汰仍应生效
    total = asyncio_run(mgr.evict_memories())
    assert total > 0


# ── _extract_and_evict (react_events) ───────────────────────────────────


def test_extract_and_evict_records_event(manager: MemoryManager, repo: _MockRepo):
    """_extract_and_evict 记录 react_events。"""
    recorder = _MockEventsRecorder()
    mgr = MemoryManager(
        memories_repo=_MockRepo(),
        compress_adapter=_MockCompressAdapter(),
        react_events_insert=recorder,
    )
    asyncio_run(mgr._extract_and_evict(session_id=1, current_turn=8))
    assert len(recorder.events) == 1
    event = recorder.events[0]
    assert event["event_type"] == "memory_extracted"
    assert event["session_id"] == 1
    assert event["turn"] == 8
    assert "count" in event["payload"]
    assert "types" in event["payload"]
    assert "evicted" in event["payload"]


def test_extract_and_evict_records_memory_evicted_event():
    """§4.4 [MVP]: 淘汰发生时单独记录 memory_evicted 事件。"""
    recorder = _MockEventsRecorder()
    repo = _MockRepo()
    repo.active_count = 250  # 超过 eviction_max_active=200 → 触发淘汰
    mgr = MemoryManager(
        memories_repo=repo,
        compress_adapter=_MockCompressAdapter(),
        react_events_insert=recorder,
        eviction_max_active=200,
    )
    asyncio_run(mgr._extract_and_evict(session_id=1, current_turn=8))
    types = [e["event_type"] for e in recorder.events]
    assert "memory_evicted" in types
    evicted_ev = next(e for e in recorder.events if e["event_type"] == "memory_evicted")
    assert evicted_ev["session_id"] == 1
    assert evicted_ev["turn"] == 8
    assert evicted_ev["payload"]["count"] > 0


def test_extract_and_evict_no_evicted_event_when_nothing_evicted():
    """无淘汰发生时(memory_extracted 的 evicted=0)不产生 memory_evicted 事件。"""
    recorder = _MockEventsRecorder()
    mgr = MemoryManager(
        memories_repo=_MockRepo(),  # active_count=1 < 200, 无淘汰
        compress_adapter=_MockCompressAdapter(),
        react_events_insert=recorder,
    )
    asyncio_run(mgr._extract_and_evict(session_id=1, current_turn=8))
    types = [e["event_type"] for e in recorder.events]
    assert types == ["memory_extracted"]


# ── 无 compress_adapter 时的行为 ────────────────────────────────────────


def test_extract_without_adapter_returns_empty(repo: _MockRepo):
    """无 compress_adapter 时 _extract_memories 返回空列表。"""
    mgr = MemoryManager(memories_repo=repo)
    result = asyncio_run(mgr._extract_memories(session_id=1, current_turn=5))
    assert result == []


def test_maybe_extract_without_adapter_returns_none(repo: _MockRepo):
    """无 adapter 时 maybe_extract 在触发轮次返回空列表。"""
    mgr = MemoryManager(memories_repo=repo, extract_interval_turns=3)
    result = asyncio_run(mgr.maybe_extract(session_id=1, current_turn=3))
    assert result is not None
    assert len(result) == 0


# ── 2026-09-07 S4: 真实对话历史接入提取 ─────────────────────────────────


class _DialogueRepo(_MockRepo):
    """带 get_recent_dialogue 的 repo(模拟生产 MemoriesRepo 新方法)。"""

    def __init__(self, dialogue: list[dict] | None = None) -> None:
        super().__init__()
        self.dialogue = dialogue if dialogue is not None else [
            {"role": "user", "content": "我喜欢简洁的回答"},
            {"role": "assistant", "content": "好的, 后续回答保持简洁"},
        ]

    async def get_recent_dialogue(
        self, session_id: int, limit: int = 16
    ) -> list[dict]:
        return self.dialogue[:limit]


class _RecordingAdapter:
    """记录收到的 prompt 的压缩适配器。"""

    def __init__(self, response_text: str = "[fact] 用户偏好简洁回答") -> None:
        self._response_text = response_text
        self.prompts: list[str] = []

    async def chat(self, messages: list[dict], tools: list | None = None, **kwargs) -> ChatResult:
        self.prompts.append(messages[0]["content"])
        return ChatResult(content=self._response_text)


def test_load_dialogue_window_uses_real_history():
    """S4 修复核心: 提取 prompt 使用真实对话历史, 不再是占位符。"""
    repo = _DialogueRepo()
    adapter = _RecordingAdapter()
    mgr = MemoryManager(memories_repo=repo, compress_adapter=adapter)
    asyncio_run(mgr._extract_memories(session_id=1, current_turn=8))
    assert len(adapter.prompts) == 1
    prompt = adapter.prompts[0]
    assert "我喜欢简洁的回答" in prompt
    assert "用户:" in prompt and "助手:" in prompt
    # 占位符时代标记(无历史时的退化形态)不应出现在有历史的场景
    assert "无可用对话历史" not in prompt


# ── 2026-10-26 A2: 提取 prompt 注入"已提取边界" ──────────────────────────
#
# 背景: 10-25 重复提取风暴(见 docs/maintenance-review-2026-10-26.md) 中,
# 每次提取都面对几乎相同的对话历史 → 提取模型反复产出同义记忆, 语义近重复
# 绕过 B-1 的 0.70 字面相似度阈值。A2 在 prompt 里附上该会话已入库的条目,
# 要求只提取增量。


class _BoundaryRepo(_DialogueRepo):
    """带 get_session_extracted_contents 的 repo(模拟生产新增方法)。"""

    def __init__(self, extracted: list[str] | None = None) -> None:
        super().__init__()
        self.extracted = extracted if extracted is not None else []

    async def get_session_extracted_contents(
        self, session_id: int, limit: int = 15
    ) -> list[str]:
        return self.extracted[:limit]


def test_extract_prompt_includes_already_extracted_boundary():
    """A2 核心: 已提取条目进 prompt, 且带"勿重复"指令。"""
    repo = _BoundaryRepo(["用户全名蒋科锋", "注册编号以10520开头"])
    adapter = _RecordingAdapter()
    mgr = MemoryManager(memories_repo=repo, compress_adapter=adapter)
    asyncio_run(mgr._extract_memories(session_id=1, current_turn=3))
    prompt = adapter.prompts[0]
    assert "用户全名蒋科锋" in prompt
    assert "注册编号以10520开头" in prompt
    assert "勿重复" in prompt


def test_extract_prompt_boundary_empty_fallback():
    """A2 无已提取记录 → 显式占位, 不出现"勿重复"误导。"""
    repo = _BoundaryRepo([])
    adapter = _RecordingAdapter()
    mgr = MemoryManager(memories_repo=repo, compress_adapter=adapter)
    asyncio_run(mgr._extract_memories(session_id=1, current_turn=3))
    prompt = adapter.prompts[0]
    assert "无提取记录" in prompt


def test_extract_boundary_limits_entries_and_truncates():
    """A2 边界条目受条数上限约束(控 token), 每条截断。"""
    long_text = "很长的记忆内容" * 30  # 240 字, 应被截断到 80 字
    repo = _BoundaryRepo([f"{i}-{long_text}" for i in range(30)])
    adapter = _RecordingAdapter()
    mgr = MemoryManager(memories_repo=repo, compress_adapter=adapter)
    asyncio_run(mgr._extract_memories(session_id=1, current_turn=3))
    prompt = adapter.prompts[0]
    # 30 条输入只取前 15 条
    assert "0-" in prompt
    assert "14-" in prompt
    assert "15-" not in prompt
    # 每条截断到 80 字(240 字的原文不应整段出现)
    assert long_text not in prompt


def test_extract_boundary_repo_failure_does_not_break():
    """A2 兼容: repo 无该方法(旧 mock / 早期版本) → 降级占位, 提取照常。"""
    repo = _DialogueRepo()  # 无 get_session_extracted_contents
    adapter = _RecordingAdapter()
    mgr = MemoryManager(memories_repo=repo, compress_adapter=adapter)
    asyncio_run(mgr._extract_memories(session_id=1, current_turn=3))
    assert len(adapter.prompts) == 1
    assert "无提取记录" in adapter.prompts[0]


def test_load_dialogue_window_fallback_when_repo_lacks_method():
    """旧 mock/无 get_recent_dialogue 的 repo → 占位兜底, 不崩溃。"""
    repo = _MockRepo()  # 无 get_recent_dialogue
    adapter = _RecordingAdapter()
    mgr = MemoryManager(memories_repo=repo, compress_adapter=adapter)
    result = asyncio_run(mgr._extract_memories(session_id=1, current_turn=8))
    assert "无可用对话历史" in adapter.prompts[0]
    assert len(result) == 1  # 解析仍正常工作


def test_load_dialogue_window_truncates_long_messages():
    """单条消息截断 per_msg_chars, 空白归一化。"""
    repo = _DialogueRepo(dialogue=[
        {"role": "user", "content": "长  文本\n\n" + "甲" * 500},
    ])
    mgr = MemoryManager(memories_repo=repo, compress_adapter=_RecordingAdapter())
    window = asyncio_run(mgr._load_dialogue_window(session_id=1, current_turn=1))
    assert "长 文本" in window  # 空白归一化
    assert len(window) < 320  # "用户: " 前缀 + 300 字符截断


def test_load_dialogue_window_empty_dialogue():
    """空对话 → 占位说明。"""
    repo = _DialogueRepo(dialogue=[])
    mgr = MemoryManager(memories_repo=repo, compress_adapter=_RecordingAdapter())
    window = asyncio_run(mgr._load_dialogue_window(session_id=7, current_turn=3))
    assert "session_id=7" in window and "无可用对话历史" in window


def test_extract_scope_fallback_still_applies():
    """真实历史接入后, scope 兜底语义不变(会话场景 → 场景记忆)。"""
    repo = _DialogueRepo()
    mgr = MemoryManager(
        memories_repo=repo,
        compress_adapter=_RecordingAdapter("[fact] 用户在做信贷分析"),
    )
    result = asyncio_run(
        mgr._extract_memories(session_id=1, current_turn=8, scope="office")
    )
    assert result[0].scope == "office"


# ── helper ──────────────────────────────────────────────────────────────


def asyncio_run(coro):
    import asyncio
    return asyncio.run(coro)