"""项目优化(opencode 借鉴) - Doom Loop 死循环检测测试。

覆盖:
- _detect_tool_loop: same_args(同参数重复) / same_tool(同工具高频)
- 循环检测 → 注入提示消息(仅内存) + tool_loop_detected 事件
- 提示超限仍循环 → 强制终止本轮
- 正常工具调用不误报
- status_bar 环境注入(workspace/platform)
"""
import asyncio
import os

import asyncpg

from private_agent.core.context_manager import ContextManager
from private_agent.core.react_loop import ReactLoop
from private_agent.core.status_bar import AgentStatusBar
from private_agent.models.base import ChatResult
from private_agent.storage import migrations

TEST_DSN = os.environ.get(
    "PA_TEST_DSN",
    "postgresql://postgres:123123@localhost:5432/private_agent_test",
)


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


async def _create_session(conn):
    return await conn.fetchval(
        "INSERT INTO sessions (title, model_id) VALUES ($1, $2) RETURNING id",
        "test-loop", "mock",
    )


class _MockAdapter:
    provider_name = "mock"

    def __init__(self, responses):
        self._responses = list(responses)
        self._idx = 0

    async def chat(self, messages, tools=None, max_tokens=None, **kwargs):
        r = self._responses[self._idx]
        self._idx += 1
        return r




def _make_sink(events):
    """构造 async event_sink(ReactLoop._emit_event 需要 awaitable)。"""
    async def _sink(ev):
        events.append(ev)
    return _sink


def _echo_tool(name="echo"):
    from private_agent.tools.defs import ToolDef, ToolResult

    async def _h(args):
        return ToolResult(output="ok")

    return ToolDef(
        name=name, description="echo", parameters_schema={"type": "object"},
        handler=_h,
    )


def _tool_call(name, args_str='{"text": "x"}'):
    return ChatResult(
        content="", used_provider="mock",
        tool_calls=[{
            "id": "c1", "type": "function",
            "function": {"name": name, "arguments": args_str},
        }],
    )


# ── _detect_tool_loop 单元 ──

def test_detect_same_args_loop():
    """同参数重复 ≥3 次 → same_args。"""
    _setup_schema()

    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            session_id = await _create_session(conn)
            cm = ContextManager(session_id=session_id, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            loop = ReactLoop(session_id=session_id, context_manager=cm,
                             adapter=_MockAdapter([]), tools=[], conn=conn,
                             cfg={"context": {"status_bar": {"enabled": False}}})
            assert loop._detect_tool_loop("web_search", {"q": "weather"}) is None
            assert loop._detect_tool_loop("web_search", {"q": "weather"}) is None
            # 第三次同参数 → same_args
            assert loop._detect_tool_loop("web_search", {"q": "weather"}) == "same_args"
        finally:
            await conn.close()

    asyncio.run(_run())


def test_detect_same_tool_loop():
    """同工具高频且参数种类少(<3) → same_tool。

    2026-08-10 修复(蒋先生反馈"批量记忆被判死循环"): same_tool 分支新增
    `len(set(same_tool_keys)) < 3` 条件 —— 参数各异的高频调用视为合法批量/
    遍历操作放行, 参数高度重复才判死循环。故本测试用 2 种参数交替 5 次,
    满足"参数种类 < 3"触发条件。
    """
    _setup_schema()

    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            session_id = await _create_session(conn)
            cm = ContextManager(session_id=session_id, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            loop = ReactLoop(session_id=session_id, context_manager=cm,
                             adapter=_MockAdapter([]), tools=[], conn=conn,
                             cfg={"context": {"status_bar": {"enabled": False}}})
            # 2 种参数交替, 参数种类=2 < 3, 满足 same_tool 触发条件
            params = ["query0", "query0", "query1", "query1", "query0"]
            for i in range(4):
                assert loop._detect_tool_loop("web_search", {"q": params[i]}) is None
            # 第 5 次同工具(参数种类仍 < 3) → same_tool
            assert loop._detect_tool_loop("web_search", {"q": params[4]}) == "same_tool"
        finally:
            await conn.close()

    asyncio.run(_run())


def test_same_tool_allows_distinct_args_batch():
    """同工具高频但参数全不同 → 放行(2026-08-10 修复回归测试)。

    批量记忆多只股票/批量查询多只基金等合法操作: 同工具不同参数高频调用
    不应被判死循环。这是 2026-08-10 修复的核心语义, 防止未来回退到
    "批量记忆误判"。
    """
    _setup_schema()

    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            session_id = await _create_session(conn)
            cm = ContextManager(session_id=session_id, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            loop = ReactLoop(session_id=session_id, context_manager=cm,
                             adapter=_MockAdapter([]), tools=[], conn=conn,
                             cfg={"context": {"status_bar": {"enabled": False}}})
            # 6 个完全不同的参数(参数种类=6 ≥ 3) → 放行
            for i in range(6):
                assert loop._detect_tool_loop("memory_save", {"key": f"stock_{i}"}) is None
        finally:
            await conn.close()

    asyncio.run(_run())


def test_no_false_positive_on_alternating():
    """交替工具调用不误报。"""
    _setup_schema()

    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            session_id = await _create_session(conn)
            cm = ContextManager(session_id=session_id, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            loop = ReactLoop(session_id=session_id, context_manager=cm,
                             adapter=_MockAdapter([]), tools=[], conn=conn,
                             cfg={"context": {"status_bar": {"enabled": False}}})
            for i in range(10):
                name = "tool_a" if i % 2 == 0 else "tool_b"
                assert loop._detect_tool_loop(name, {"n": i}) is None
        finally:
            await conn.close()

    asyncio.run(_run())


# ── ReactLoop 集成: 循环提示注入 + 强制终止 ──

def test_loop_detected_injects_note_and_emits_event():
    """循环检测 → 注入提示消息 + tool_loop_detected 事件(不入库误伤)。"""
    _setup_schema()

    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            session_id = await _create_session(conn)
            cm = ContextManager(session_id=session_id, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            echo = _echo_tool()
            # 三轮都调用相同参数的 echo → 第三轮触发循环提示
            adapter = _MockAdapter(responses=[
                _tool_call("echo", '{"text": "x"}'),
                _tool_call("echo", '{"text": "x"}'),
                _tool_call("echo", '{"text": "x"}'),  # 第3次: 触发 same_args 检测
                ChatResult(content="final answer", used_provider="mock"),
            ])
            events = []
            loop = ReactLoop(
                session_id=session_id, context_manager=cm,
                adapter=adapter, tools=[echo], conn=conn,
                cfg={"context": {"status_bar": {"enabled": False},
                                 "loop": {"max_warnings": 1}}},
                event_sink=_make_sink(events),
            )
            await loop.run_turn("loop test")
            # 触发了循环检测(事件)
            loop_evts = [e for e in events if e.get("event_type") == "tool_loop_detected"]
            assert len(loop_evts) == 1
            assert loop_evts[0]["payload"]["loop_type"] == "same_args"
            assert loop_evts[0]["payload"]["tool_name"] == "echo"
            # 模型第三轮收到注入的提示消息(仅内存, 不持久化)
            assert cm.active_zone.messages  # 提示消息存在
            # DB 中无提示消息(仅内存注入)
            n_db = await conn.fetchval(
                "SELECT COUNT(*) FROM messages WHERE session_id=$1 AND content LIKE '[System Note]%'",
                session_id,
            )
            assert n_db == 0
        finally:
            await conn.close()

    asyncio.run(_run())


def test_loop_warning_exceeds_forces_stop():
    """循环提示超限 + 已给过换工具机会仍循环 → 强制终止本轮。

    2026-10-27(A3) 变更语义: max_warnings 用尽后不再立即强杀, 而是先给一次
    "必须换工具或直接作答"的最后机会(force_switch), 再下一次才 force_stop。

    max_warnings=1 的时序:
      iter1/iter2 正常 → iter3 第1次警告 → iter4 最后一次机会(执行)
      → iter5 force_stop(不执行)
    """
    _setup_schema()

    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            session_id = await _create_session(conn)
            cm = ContextManager(session_id=session_id, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            echo = _echo_tool()
            adapter = _MockAdapter(responses=[
                _tool_call("echo", '{"text": "x"}'),
                _tool_call("echo", '{"text": "x"}'),
                _tool_call("echo", '{"text": "x"}'),  # 第3次: 触发提示
                _tool_call("echo", '{"text": "x"}'),  # 第4次: 最后机会
                _tool_call("echo", '{"text": "x"}'),  # 第5次: 仍循环 → 强制终止
            ])
            events = []
            loop = ReactLoop(
                session_id=session_id, context_manager=cm,
                adapter=adapter, tools=[echo], conn=conn,
                cfg={"context": {"status_bar": {"enabled": False},
                                 "loop": {"max_warnings": 1}}},
                event_sink=_make_sink(events),
            )
            await loop.run_turn("loop test")
            finals = [e for e in events if e.get("event_type") == "final"]
            assert finals, "应产生 final(强制终止消息)"
            assert "死循环" in finals[-1]["payload"]["content"]
            # 只执行了 4 次 echo(第5次被终止, 未执行)
            n_tool_result = len([e for e in events if e.get("event_type") == "tool_result"])
            assert n_tool_result == 4
            # 事件序列: 警告 → 最后机会 → 强杀
            loop_evts = [
                e["payload"] for e in events
                if e.get("event_type") == "tool_loop_detected"
            ]
            assert len(loop_evts) == 3
            assert not loop_evts[0].get("force_switch")
            assert not loop_evts[0].get("force_stop")
            assert loop_evts[1].get("force_switch") is True
            assert loop_evts[2].get("force_stop") is True
        finally:
            await conn.close()

    asyncio.run(_run())


def test_last_chance_lets_model_switch_tool():
    """A3: 最后一次机会里模型改用其他工具/直接作答 → 本轮不白跑。"""
    _setup_schema()

    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            session_id = await _create_session(conn)
            cm = ContextManager(session_id=session_id, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            echo = _echo_tool()
            other = _echo_tool(name="other")
            adapter = _MockAdapter(responses=[
                _tool_call("echo", '{"text": "x"}'),
                _tool_call("echo", '{"text": "x"}'),
                _tool_call("echo", '{"text": "x"}'),   # 第3次: 警告
                _tool_call("other", '{"text": "y"}'),  # 第4次: 听劝换了工具
                ChatResult(content="基于已有信息作答", used_provider="mock"),
            ])
            events = []
            loop = ReactLoop(
                session_id=session_id, context_manager=cm,
                adapter=adapter, tools=[echo, other], conn=conn,
                cfg={"context": {"status_bar": {"enabled": False},
                                 "loop": {"max_warnings": 1}}},
                event_sink=_make_sink(events),
            )
            await loop.run_turn("loop test")
            finals = [e for e in events if e.get("event_type") == "final"]
            assert finals
            # 拿到了正常答案, 不是"死循环已终止"
            assert "死循环" not in finals[-1]["payload"]["content"]
            # 换的工具被真正执行了
            called = [
                e["payload"]["tool_name"] for e in events
                if e.get("event_type") == "tool_result"
            ]
            assert "other" in called
        finally:
            await conn.close()

    asyncio.run(_run())


# ── A1: 完整参数指纹(不截断) ──

def test_prefix_truncation_no_longer_causes_false_positive():
    """A1 核心回归: 前 200 字符相同、尾部不同的参数不得被判 same_args。

    复刻 10-27 会话 56160 的真实形态 —— 6 次 code_execution 共享同一段
    import/header 样板前缀, 差异(URL 与正则)全落在第 200 字符之后。
    旧实现 `[:200]` 截断后指纹完全相同 → 误杀。
    """
    _setup_schema()

    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            session_id = await _create_session(conn)
            cm = ContextManager(session_id=session_id, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            loop = ReactLoop(session_id=session_id, context_manager=cm,
                             adapter=_MockAdapter([]), tools=[], conn=conn,
                             cfg={"context": {"status_bar": {"enabled": False}}})
            boilerplate = (
                "import urllib.request, ssl, re, urllib.parse, time\n"
                "ctx = ssl.create_default_context()\n"
                "HDR = {'User-Agent': 'Mozilla/5.0 ...'}\n"
                + "# padding " + "x" * 180 + "\n"
            )
            assert len(boilerplate) > 200
            for suffix in ("URL_A", "URL_B", "URL_C", "URL_D"):
                assert loop._detect_tool_loop(
                    "code_execution", {"code": boilerplate + suffix}
                ) is None
        finally:
            await conn.close()

    asyncio.run(_run())


def test_same_args_skipped_when_results_differ():
    """A1 结果维度: 参数相同但每次结果不同 → 不算无进展的死循环。"""
    _setup_schema()

    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            session_id = await _create_session(conn)
            cm = ContextManager(session_id=session_id, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            loop = ReactLoop(session_id=session_id, context_manager=cm,
                             adapter=_MockAdapter([]), tools=[], conn=conn,
                             cfg={"context": {"status_bar": {"enabled": False}}})
            args = {"query": "实时金价"}
            key = loop._trace_key("web_search", args)
            assert loop._detect_tool_loop("web_search", args) is None
            loop._record_tool_output(key, "金价 601.2")
            assert loop._detect_tool_loop("web_search", args) is None
            loop._record_tool_output(key, "金价 602.7")   # 结果变了
            # 第 3 次同参, 但结果有差异 → 放行
            assert loop._detect_tool_loop("web_search", args) is None
            loop._record_tool_output(key, "金价 602.9")
        finally:
            await conn.close()

    asyncio.run(_run())


def test_same_args_still_detected_when_results_identical():
    """A1 结果维度不能放过真死循环: 参数同且结果同 → 照判 same_args。"""
    _setup_schema()

    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            session_id = await _create_session(conn)
            cm = ContextManager(session_id=session_id, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            loop = ReactLoop(session_id=session_id, context_manager=cm,
                             adapter=_MockAdapter([]), tools=[], conn=conn,
                             cfg={"context": {"status_bar": {"enabled": False}}})
            args = {"query": "weather"}
            key = loop._trace_key("web_search", args)
            assert loop._detect_tool_loop("web_search", args) is None
            loop._record_tool_output(key, "same payload")
            assert loop._detect_tool_loop("web_search", args) is None
            loop._record_tool_output(key, "same payload")
            assert loop._detect_tool_loop("web_search", args) == "same_args"
        finally:
            await conn.close()

    asyncio.run(_run())


# ── A2: 警告文案 ──

def test_same_args_note_guides_tool_switch():
    """A2: 文案不得再断言"参数完全相同", 必须给出"工具失效→换工具"的指引。"""
    _setup_schema()

    async def _run():
        conn = await asyncpg.connect(TEST_DSN)
        try:
            session_id = await _create_session(conn)
            cm = ContextManager(session_id=session_id, system_prompt="sys", tools=[])
            await cm.build_initial(conn)
            loop = ReactLoop(session_id=session_id, context_manager=cm,
                             adapter=_MockAdapter([]), tools=[], conn=conn,
                             cfg={"context": {"status_bar": {"enabled": False}}})
            note = loop._loop_note_message("same_args", "web_search")
            # 旧文案的错误断言必须消失
            assert "完全相同的参数" not in note
            # 必须包含"换了参数仍无效果 = 工具失效 → 换工具/换数据源"
            assert "不可用" in note or "失效" in note
            assert "其他工具" in note
            # 也必须给出"直接作答 + 说明缺口"的退路
            assert "作答" in note
            # A3 的最后机会文案: 必须明确"下一次触发就终止"
            switch_note = loop._loop_switch_note("web_search")
            assert "终止" in switch_note
            assert "二选一" in switch_note
        finally:
            await conn.close()

    asyncio.run(_run())


# ── status_bar 环境注入 ──

def test_status_bar_injects_environment():
    """状态栏注入工作目录/平台行(运行时环境信息)。"""
    bar = AgentStatusBar()
    text = bar.render(state="acting", turn=1, iteration=0, max_iterations=10,
                      workspace="D:\\Private agent", platform="Windows")
    assert "工作目录: D:\\Private agent" in text
    assert "运行平台: Windows" in text
    # 不传时无环境行(兼容旧调用)
    text2 = bar.render(state="idle")
    assert "工作目录:" not in text2
