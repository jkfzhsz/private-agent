"""2026-12-23 对话形态闸门 —— ReactLoop 集成测试(真实测试库)。

覆盖: 当轮预算 / turn_mode 事件落库 / 模式块注入与审计 / 产物门 /
工具可见性不变 / 无决策旧行为零回归。
"""
from __future__ import annotations

import asyncio
import json
import os

import asyncpg
import pytest

from private_agent.core.context_manager import ContextManager
from private_agent.core.react_loop import ReactLoop, ReactLoopState
from private_agent.core.turn_mode import (
    CHAT,
    DELIVER,
    LOOKUP,
    TurnModeDecision,
)
from private_agent.models.base import ChatResult, ModelCapability
from private_agent.storage import migrations
from private_agent.tools.defs import ECHO_TOOL, ToolDef, ToolResult

TEST_DSN = os.environ.get(
    "PA_TEST_DSN",
    "postgresql://postgres:123123@localhost:5432/private_agent_test",
)

_CFG = {
    "context": {
        "turn_mode": {
            "enabled": True,
            "budgets": {"chat": 2, "lookup": 4, "deliver": 8},
        }
    }
}


def _setup_schema() -> None:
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


@pytest.fixture(scope="module", autouse=True)
def _schema_once():
    _setup_schema()
    yield


class _MockAdapter:
    provider_name = "mock"
    capability = ModelCapability(
        streaming=False, function_calling=True, vision=False, json_mode=False
    )

    def __init__(self, responses: list[ChatResult]) -> None:
        self._responses = list(responses)
        self._idx = 0
        self.chat_calls: list[tuple[list[dict], list[dict] | None]] = []

    async def chat(self, messages, tools=None, max_tokens=None, require_vision=False):
        self.chat_calls.append((list(messages), list(tools) if tools else None))
        if self._idx >= len(self._responses):
            raise RuntimeError(f"mock adapter exhausted: idx={self._idx}")
        result = self._responses[self._idx]
        self._idx += 1
        return result


async def _new_session(conn) -> int:
    return await conn.fetchval(
        "INSERT INTO sessions (title, model_id) VALUES ($1, $2) RETURNING id",
        "test-turn-mode",
        "mock-glm",
    )


def _make_file_write_tool(calls: list) -> ToolDef:
    """真实名字的落盘工具(handler 只记录是否被执行)。"""

    async def _handler(args):
        calls.append(dict(args))
        return ToolResult(output="written")

    return ToolDef(
        name="file_write",
        description="write a file (test stub)",
        parameters_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
        handler=_handler,
    )


def _file_write_call(args: str = '{"path":"a.txt","content":"x"}') -> dict:
    return {
        "id": "call_fw_1",
        "type": "function",
        "function": {"name": "file_write", "arguments": args},
    }


def _echo_call() -> dict:
    return {
        "id": "call_echo_1",
        "type": "function",
        "function": {"name": "echo", "arguments": '{"text":"hi"}'},
    }


def _parse_payload(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        return json.loads(raw)
    return {}


async def _fetch_events(conn, session_id: int, event_type: str) -> list[dict]:
    rows = await conn.fetch(
        "SELECT turn, payload FROM react_events "
        "WHERE session_id=$1 AND event_type=$2 ORDER BY id",
        session_id,
        event_type,
    )
    return [{"turn": r["turn"], "payload": _parse_payload(r["payload"])} for r in rows]


# ── 预算 ─────────────────────────────────────────────────────────────────────


def test_chat_mode_budget_applied_and_provider_limit_is_ceiling():
    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            # chat 预算 2 (base 10)
            sid1 = await _new_session(conn)
            cm1 = ContextManager(session_id=sid1, system_prompt="sys", tools=[])
            await cm1.build_initial(conn)
            loop1 = ReactLoop(
                session_id=sid1,
                context_manager=cm1,
                adapter=_MockAdapter([ChatResult(content="ok", used_provider="mock")]),
                tools=[],
                conn=conn,
                cfg=_CFG,
                turn_mode=TurnModeDecision(mode=CHAT, artifact_allowed=False),
            )
            await loop1.run_turn("hi")

            # deliver 预算 8, 但 provider 硬上限 5 → 取 5
            sid2 = await _new_session(conn)
            cm2 = ContextManager(session_id=sid2, system_prompt="sys", tools=[])
            await cm2.build_initial(conn)
            loop2 = ReactLoop(
                session_id=sid2,
                context_manager=cm2,
                adapter=_MockAdapter([ChatResult(content="ok", used_provider="mock")]),
                tools=[],
                conn=conn,
                cfg=_CFG,
                provider_limits={"max_turns": 5},
                turn_mode=TurnModeDecision(mode=DELIVER, artifact_allowed=True),
            )
            await loop2.run_turn("go")
            return loop1.max_iterations, loop2.max_iterations
        finally:
            await conn.close()

    m1, m2 = asyncio.run(_run())
    assert m1 == 2
    assert m2 == 5


def test_without_decision_budget_is_legacy_value():
    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            sid = await _new_session(conn)
            cm = ContextManager(session_id=sid, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            loop = ReactLoop(
                session_id=sid,
                context_manager=cm,
                adapter=_MockAdapter([ChatResult(content="ok", used_provider="mock")]),
                tools=[],
                conn=conn,
                cfg=_CFG,
            )
            await loop.run_turn("hi")
            return loop.max_iterations
        finally:
            await conn.close()

    assert asyncio.run(_run()) == 10


# ── turn_mode 事件落库 ────────────────────────────────────────────────────────


def test_turn_mode_event_persisted_with_payload():
    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            sid = await _new_session(conn)
            cm = ContextManager(session_id=sid, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            loop = ReactLoop(
                session_id=sid,
                context_manager=cm,
                adapter=_MockAdapter([ChatResult(content="ok", used_provider="mock")]),
                tools=[],
                conn=conn,
                cfg=_CFG,
                turn_mode=TurnModeDecision(
                    mode=CHAT, artifact_allowed=False, source="rule_greeting"
                ),
            )
            await loop.run_turn("你好")
            return await _fetch_events(conn, sid, "turn_mode")
        finally:
            await conn.close()

    rows = asyncio.run(_run())
    assert len(rows) == 1
    p = rows[0]["payload"]
    assert p["mode"] == CHAT
    assert p["artifact_allowed"] is False
    assert p["source"] == "rule_greeting"
    assert p["budget"] == 2
    assert p["shadow"] is False


# ── 模式块注入(第 1 迭代, 瞬时, 不落 messages 表) ────────────────────────────


def test_mode_block_injected_only_first_iteration_and_audited():
    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            sid = await _new_session(conn)
            cm = ContextManager(
                session_id=sid, system_prompt="sys", tools=[ECHO_TOOL]
            )
            await cm.build_initial(conn)
            adapter = _MockAdapter(
                [
                    ChatResult(
                        content="", tool_calls=[_echo_call()], used_provider="mock"
                    ),
                    ChatResult(content="final answer", used_provider="mock"),
                ]
            )
            loop = ReactLoop(
                session_id=sid,
                context_manager=cm,
                adapter=adapter,
                tools=[ECHO_TOOL],
                conn=conn,
                cfg=_CFG,
                turn_mode=TurnModeDecision(mode=CHAT, artifact_allowed=False),
            )
            await loop.run_turn("hi")
            events = []
            while not loop.event_queue.empty():
                events.append(loop.event_queue.get_nowait())
            audit = await _fetch_events(conn, sid, "context_injected")
            persisted_user = await conn.fetchval(
                "SELECT count(*) FROM messages WHERE session_id=$1 AND role='user'",
                sid,
            )
            return adapter.chat_calls, audit, persisted_user, events
        finally:
            await conn.close()

    calls, audit, persisted_user, events = asyncio.run(_run())
    # 两次模型调用: 仅第 1 次的消息末尾带模式块
    first_contents = [m.get("content") or "" for m in calls[0][0]]
    second_contents = [m.get("content") or "" for m in calls[1][0]]
    assert any(c.startswith("[本轮形态：直答]") for c in first_contents)
    assert not any("[本轮形态：" in c for c in second_contents)
    # 瞬时注入: messages 表里只有用户原文
    assert persisted_user == 1
    # 审计事件
    tm_audit = [a for a in audit if a["payload"].get("source") == "turn_mode"]
    assert len(tm_audit) == 1
    assert tm_audit[0]["payload"]["mode"] == CHAT
    assert tm_audit[0]["payload"]["artifact_allowed"] is False
    # 正常走完 2 迭代产出 final
    assert events[-1]["event_type"] == "final"


# ── 产物门 ───────────────────────────────────────────────────────────────────


def test_artifact_gate_rejects_file_write_and_returns_guidance():
    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            sid = await _new_session(conn)
            executed: list = []
            fw_tool = _make_file_write_tool(executed)
            cm = ContextManager(
                session_id=sid, system_prompt="sys", tools=[fw_tool]
            )
            await cm.build_initial(conn)
            adapter = _MockAdapter(
                [
                    ChatResult(
                        content="", tool_calls=[_file_write_call()], used_provider="mock"
                    ),
                    ChatResult(content="已直接在对话中回答", used_provider="mock"),
                ]
            )
            loop = ReactLoop(
                session_id=sid,
                context_manager=cm,
                adapter=adapter,
                tools=[fw_tool],
                conn=conn,
                cfg=_CFG,
                turn_mode=TurnModeDecision(mode=LOOKUP, artifact_allowed=False),
            )
            await loop.run_turn("查一下这个数据")
            events = []
            while not loop.event_queue.empty():
                events.append(loop.event_queue.get_nowait())
            gate_rows = await _fetch_events(conn, sid, "turn_mode_gate_rejected")
            tool_msgs = await conn.fetch(
                "SELECT content FROM messages WHERE session_id=$1 AND role='tool'",
                sid,
            )
            return executed, events, gate_rows, [r["content"] for r in tool_msgs], adapter
        finally:
            await conn.close()

    executed, events, gate_rows, tool_msgs, adapter = asyncio.run(_run())
    # 落盘工具未执行
    assert executed == []
    # 事件: tool_result 带门控错误与 guidance
    tool_results = [e for e in events if e["event_type"] == "tool_result"]
    assert len(tool_results) == 1
    assert tool_results[0]["payload"]["error"].startswith("turn_mode_gate")
    assert "不创建文件产物" in tool_results[0]["payload"]["output"]
    # 模型第二轮看到 guidance, 可继续正常收尾
    second_call_text = "\n".join(
        (m.get("content") or "") for m in adapter.chat_calls[1][0]
    )
    assert "不创建文件产物" in second_call_text
    assert events[-1]["event_type"] == "final"
    assert len(gate_rows) == 1
    assert gate_rows[0]["payload"]["tool_name"] == "file_write"
    assert gate_rows[0]["payload"]["artifact_allowed"] is False
    # 落库 tool 消息同样带 guidance
    assert any("不创建文件产物" in c for c in tool_msgs)
    # 工具可见性不变: 门控轮的 schema 仍包含 file_write
    first_call_tools = adapter.chat_calls[0][1] or []
    names = {
        (t.get("function") or {}).get("name") for t in first_call_tools
    }
    assert "file_write" in names


def test_artifact_gate_allows_when_artifact_allowed():
    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            sid = await _new_session(conn)
            executed: list = []
            fw_tool = _make_file_write_tool(executed)
            cm = ContextManager(
                session_id=sid, system_prompt="sys", tools=[fw_tool]
            )
            await cm.build_initial(conn)
            adapter = _MockAdapter(
                [
                    ChatResult(
                        content="", tool_calls=[_file_write_call()], used_provider="mock"
                    ),
                    ChatResult(content="done", used_provider="mock"),
                ]
            )
            loop = ReactLoop(
                session_id=sid,
                context_manager=cm,
                adapter=adapter,
                tools=[fw_tool],
                conn=conn,
                cfg=_CFG,
                turn_mode=TurnModeDecision(mode=DELIVER, artifact_allowed=True),
            )
            await loop.run_turn("生成报告")
            gate_rows = await _fetch_events(conn, sid, "turn_mode_gate_rejected")
            return executed, gate_rows, loop.state
        finally:
            await conn.close()

    executed, gate_rows, state = asyncio.run(_run())
    assert len(executed) == 1
    assert gate_rows == []
    assert state == ReactLoopState.IDLE


def test_no_decision_keeps_legacy_artifact_behavior():
    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            sid = await _new_session(conn)
            executed: list = []
            fw_tool = _make_file_write_tool(executed)
            cm = ContextManager(
                session_id=sid, system_prompt="sys", tools=[fw_tool]
            )
            await cm.build_initial(conn)
            adapter = _MockAdapter(
                [
                    ChatResult(
                        content="", tool_calls=[_file_write_call()], used_provider="mock"
                    ),
                    ChatResult(content="done", used_provider="mock"),
                ]
            )
            loop = ReactLoop(
                session_id=sid,
                context_manager=cm,
                adapter=adapter,
                tools=[fw_tool],
                conn=conn,
                cfg=_CFG,
            )
            await loop.run_turn("生成报告")
            tm_rows = await _fetch_events(conn, sid, "turn_mode")
            gate_rows = await _fetch_events(conn, sid, "turn_mode_gate_rejected")
            return executed, tm_rows, gate_rows
        finally:
            await conn.close()

    executed, tm_rows, gate_rows = asyncio.run(_run())
    assert len(executed) == 1
    assert tm_rows == []
    assert gate_rows == []
