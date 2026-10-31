"""A-1 端到端回归：真实 ReactLoop 路径下的推理/正文增量合流。

验证路径 = 真实路径：mock adapter 只替换模型端点，其余（run_turn →
`_emit_reasoning`/`_emit_delta` → StreamCoalescer → `_emit_event` →
`insert_react_event` 落库）全部走生产代码。

验收口径（对应 docs/diagnosis-2026-09-30-thinking-event-storm.md §五）：
1. 逐 token 增量必须被合并 —— 事件数相对 chunk 数下降 ≥90%；
2. **内容一字不差**（合流不得丢字符、不得重复、不得乱序）；
3. `context.stream_coalesce.enabled=false` 时逐 chunk 行为可回退（对照实验）。
"""
from __future__ import annotations

import asyncio
import json
import os

import asyncpg

from private_agent.core.context_manager import ContextManager
from private_agent.core.react_loop import ReactLoop
from private_agent.models.base import ChatResult, ModelCapability
from private_agent.storage import migrations
from private_agent.tools.defs import ECHO_TOOL

TEST_DSN = os.environ.get(
    "PA_TEST_DSN",
    "postgresql://postgres:123123@localhost:5432/private_agent_test",
)


def _setup_schema() -> None:
    """重建 schema + 跑 migrate_all（与 test_react_loop.py 同口径）。"""

    async def _run() -> None:
        conn = await asyncpg.connect(TEST_DSN)
        try:
            await conn.execute("DROP SCHEMA public CASCADE")
            await conn.execute("CREATE SCHEMA public")
            await conn.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
            await migrations.migrate_all(conn)
        finally:
            await conn.close()

    asyncio.run(_run())


async def _create_session(conn: "asyncpg.Connection") -> int:
    return await conn.fetchval(
        "INSERT INTO sessions (title, model_id) VALUES ($1, $2) RETURNING id",
        "test-coalesce",
        "mock-stream",
    )


class _StreamingMockAdapter:
    """带 chat_stream 的 mock：按序回调 on_reasoning / on_delta。

    模拟推理模型逐 token 返回 reasoning_content 的真实形态 —— 09-30 事故中
    单轮 26,723 个 chunk 即由此路径产生。
    """

    provider_name = "mock-stream"
    capability = ModelCapability(
        streaming=True, function_calling=True, vision=False, json_mode=False
    )

    def __init__(
        self,
        *,
        reasoning_chunks: list[str] | None = None,
        delta_chunks: list[str] | None = None,
        content: str = "",
    ) -> None:
        self._reasoning = list(reasoning_chunks or [])
        self._deltas = list(delta_chunks or [])
        self._content = content

    async def chat_stream(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        max_tokens: int | None = None,
        on_delta=None,
        on_reasoning=None,
        require_vision: bool = False,
    ) -> ChatResult:
        for chunk in self._reasoning:
            if on_reasoning is not None:
                await on_reasoning(chunk)
        for chunk in self._deltas:
            if on_delta is not None:
                await on_delta(chunk)
        return ChatResult(content=self._content, used_provider="mock-stream")

    # 非流式兜底（部分路径会探测 chat 的存在性）
    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        max_tokens: int | None = None,
        require_vision: bool = False,
    ) -> ChatResult:
        return ChatResult(content=self._content, used_provider="mock-stream")


async def _run_turn_and_fetch(
    adapter: "_StreamingMockAdapter",
    user_message: str,
    *,
    cfg: dict | None = None,
) -> list[dict]:
    """跑一轮并取回该会话全部落库事件（含 event_type 与 payload）。"""
    conn = await asyncpg.connect(TEST_DSN)
    try:
        session_id = await _create_session(conn)
        cm = ContextManager(
            session_id=session_id, system_prompt="sys", tools=[ECHO_TOOL]
        )
        await cm.build_initial(conn)
        loop = ReactLoop(
            session_id=session_id,
            context_manager=cm,
            adapter=adapter,
            tools=[ECHO_TOOL],
            conn=conn,
            cfg=cfg,
        )
        await loop.run_turn(user_message)
        rows = await conn.fetch(
            "SELECT event_type, payload FROM react_events "
            "WHERE session_id=$1 ORDER BY id",
            session_id,
        )
        return [dict(r) for r in rows]
    finally:
        await conn.close()


def _payload(row: dict) -> dict:
    """asyncpg JSONB 默认返回 str，用前必须解析。"""
    raw = row["payload"]
    return json.loads(raw) if isinstance(raw, str) else (raw or {})


# ──────────────────────────────────────────────────────────────────────────────
# 1) 推理增量：3000 chunk → 少量块级事件，内容完整
# ──────────────────────────────────────────────────────────────────────────────

_N_CHUNKS = 3000


def test_reasoning_chunks_are_coalesced_and_content_intact() -> None:
    """A-1 主验收：推理增量合流后事件数 -90% 以上，且推理文本一字不差。"""
    _setup_schema()
    adapter = _StreamingMockAdapter(
        reasoning_chunks=["字"] * _N_CHUNKS, content="done"
    )

    rows = asyncio.run(_run_turn_and_fetch(adapter, "hi"))

    thinking = [r for r in rows if r["event_type"] == "thinking"]
    assert thinking, "至少应产出 thinking 事件（事件序列稳定）"
    assert len(thinking) < _N_CHUNKS * 0.1, (
        f"合流降幅不足: {len(thinking)} / {_N_CHUNKS}"
    )
    joined = "".join(str(_payload(r).get("reasoning") or "") for r in thinking)
    assert joined == "字" * _N_CHUNKS, "合流后推理内容必须完整且有序"


def test_delta_chunks_are_coalesced_and_content_intact() -> None:
    """正文 delta 同样合流，且前端打字内容不丢字符。"""
    _setup_schema()
    adapter = _StreamingMockAdapter(
        delta_chunks=["段"] * _N_CHUNKS, content="段" * 10
    )

    rows = asyncio.run(_run_turn_and_fetch(adapter, "hi"))

    delta_rows = [r for r in rows if r["event_type"] == "delta"]
    assert delta_rows, "应产出 delta 事件"
    assert len(delta_rows) < _N_CHUNKS * 0.1, (
        f"delta 合流降幅不足: {len(delta_rows)} / {_N_CHUNKS}"
    )
    joined = "".join(str(_payload(r).get("content") or "") for r in delta_rows)
    assert joined == "段" * _N_CHUNKS


def test_event_sequence_stays_stable_when_coalesced() -> None:
    """合流不得改变事件序列语义：thinking 必须出现在 final 之前。"""
    _setup_schema()
    adapter = _StreamingMockAdapter(
        reasoning_chunks=["思"] * 500, delta_chunks=["答"] * 500, content="答" * 5
    )

    rows = asyncio.run(_run_turn_and_fetch(adapter, "hi"))

    types = [r["event_type"] for r in rows]
    assert "final" in types
    assert types.index("thinking") < types.index("final")
    assert "delta" in types


# ──────────────────────────────────────────────────────────────────────────────
# 2) 可回退：enabled=false 恢复逐 chunk（对照实验路径）
# ──────────────────────────────────────────────────────────────────────────────


def test_coalesce_disabled_falls_back_to_per_chunk() -> None:
    """`context.stream_coalesce.enabled=false` → 回退旧行为（逐 chunk 落库）。

    这条路径同时是排障手段：若怀疑合流影响推理文本展示，可一键对照。
    """
    _setup_schema()
    adapter = _StreamingMockAdapter(reasoning_chunks=["x"] * 300, content="done")

    rows = asyncio.run(
        _run_turn_and_fetch(
            adapter,
            "hi",
            cfg={"context": {"stream_coalesce": {"enabled": False}}},
        )
    )

    thinking = [r for r in rows if r["event_type"] == "thinking"]
    assert len(thinking) == 300, f"回退路径应为逐 chunk: {len(thinking)}"
    joined = "".join(str(_payload(r).get("reasoning") or "") for r in thinking)
    assert joined == "x" * 300
