"""ToolSelector 动态工具选择测试(对话流畅度优化方向一)。"""

from __future__ import annotations

import pytest

from private_agent.tools.defs import ToolDef
from private_agent.tools.selector import (
    ToolSelector,
    clear_session_usage,
)


async def _noop_handler(args: dict):  # noqa: ANN001
    return None


def _tool(name: str, desc: str = "") -> ToolDef:
    return ToolDef(
        name=name,
        description=desc,
        parameters_schema={"type": "object", "properties": {}},
        handler=_noop_handler,
    )


@pytest.fixture
def selector_cfg() -> dict:
    return {
        "tools": {
            "tool_selection": {
                "enabled": True,
                "top_n": 5,
                "min_pool_size": 3,
                "always_include": ["code_execution"],
            }
        }
    }


def test_selector_disabled_returns_all():
    sel = ToolSelector({"tools": {"tool_selection": {"enabled": False}}})
    tools = [_tool(f"t{i}") for i in range(10)]
    assert sel.select(tools, "hello") == tools


def test_small_pool_full_injection():
    # 池 ≤ min_pool_size → 全量注入(小池无需裁剪)
    sel = ToolSelector({"tools": {"tool_selection": {"enabled": True, "top_n": 5, "min_pool_size": 3}}})
    tools = [_tool(f"t{i}") for i in range(3)]
    assert sel.select(tools, "anything") == tools


def test_top_n_cut():
    sel = ToolSelector({"tools": {"tool_selection": {"enabled": True, "top_n": 2, "min_pool_size": 3}}})
    tools = [_tool(f"t{i}") for i in range(10)]
    selected = sel.select(tools, "unrelated query xyz")
    assert len(selected) <= 2


def test_always_include_anchored():
    sel = ToolSelector({
        "tools": {"tool_selection": {
            "enabled": True, "top_n": 2, "min_pool_size": 3,
            "always_include": ["code_execution"],
        }}
    })
    tools = [_tool(f"t{i}") for i in range(10)] + [_tool("code_execution", "run python")]
    selected = sel.select(tools, "random text")
    names = {t.name for t in selected}
    assert "code_execution" in names  # 锚点必含
    assert len(selected) <= 3  # top_n(2) + 锚点(1)


def test_always_include_wildcard_prefix():
    """V1.5.1(2026-08-07): always_include 支持 fnmatch 通配前缀 ——
    记忆/搜索类 server(mcp__mempalace__*)整组工具无条件注入,
    修复 top-15 竞争把 mempalace 关键工具挤出模型可见集的根因。
    """
    sel = ToolSelector({
        "tools": {"tool_selection": {
            "enabled": True, "top_n": 2, "min_pool_size": 3,
            "always_include": ["mcp__mempalace__*"],
        }}
    })
    tools = (
        [_tool(f"t{i}") for i in range(10)]
        + [
            _tool("mcp__mempalace__mempalace_status", "palace status"),
            _tool("mcp__mempalace__mempalace_search", "search memory"),
            _tool("mcp__mempalace__mempalace_kg_query", "kg query"),
        ]
    )
    selected = sel.select(tools, "完全无关的内容 keywords")
    names = {t.name for t in selected}
    # 通配锚点下的 3 个 mempalace 工具全部无条件注入(即使与查询无关)
    assert "mcp__mempalace__mempalace_status" in names
    assert "mcp__mempalace__mempalace_search" in names
    assert "mcp__mempalace__mempalace_kg_query" in names


def test_keyword_relevance_ranking():
    # 相关工具(描述含关键词)应优先于无关工具
    sel = ToolSelector({"tools": {"tool_selection": {"enabled": True, "top_n": 3, "min_pool_size": 3}}})
    tools = [
        _tool("search_stock", "查询股票行情数据"),
        _tool("send_email", "发送邮件"),
        _tool("get_weather", "天气"),
    ]
    selected = sel.select(tools, "帮我查一下股票的价格行情")
    names = [t.name for t in selected]
    assert "search_stock" in names
    # 相关工具排名应高于无关工具
    assert names.index("search_stock") < names.index("get_weather")


def test_usage_weighting():
    # 用过的工具获得历史加权, 更可能保留
    sel = ToolSelector({"tools": {"tool_selection": {"enabled": True, "top_n": 1, "min_pool_size": 3}}})
    tools = [_tool("tool_a", "alpha beta gamma"), _tool("tool_b", "x y z w")]
    sel.record_usage("tool_a")
    sel.record_usage("tool_a")
    selected = sel.select(tools, "完全无关的查询内容 无关键词")
    assert selected[0].name == "tool_a"


def test_deterministic_same_input_same_output():
    sel = ToolSelector({"tools": {"tool_selection": {"enabled": True, "top_n": 5, "min_pool_size": 3}}})
    tools = [_tool(f"t{i}", f"desc number {i}") for i in range(10)]
    q = "查询 t1 相关的数据信息内容"
    assert [t.name for t in sel.select(tools, q)] == [t.name for t in sel.select(tools, q)]


def test_order_stable_from_pool():
    # 返回子集保持工具池原始顺序(不重排, KV 友好)
    sel = ToolSelector({"tools": {"tool_selection": {"enabled": True, "top_n": 5, "min_pool_size": 3}}})
    tools = [_tool(f"t{i}") for i in range(10)]
    selected = sel.select(tools, "query stock price 股票 行情 数据 分析")
    idx = [tools.index(t) for t in selected]
    assert idx == sorted(idx)


# ---------------------------------------------------------------------------
# 2026-11-01(缺陷 A): 跨语言别名表
# 背景: MCP 工具描述实测全为英文(mempalace 45 个含中文 = 0 个), 中文提问与
# 描述 token 重叠恒 0 → 关键词分恒 0, 排序退化为「按描述长度」。别名表是
# 显式跨语言通道, 让中文提问也能把正确的工具抬上来。
# ---------------------------------------------------------------------------


def _alias_selector(top_n: int = 1) -> ToolSelector:
    return ToolSelector({
        "tools": {"tool_selection": {
            "enabled": True, "top_n": top_n, "min_pool_size": 1,
            "keyword_aliases": {
                "mcp__mempalace__*": ["记忆", "回忆", "之前", "抽屉"],
                "mcp__mempalace__mempalace_kg_query": ["持仓", "仓位"],
                "mcp__Searchpin__*": ["抓取网页", "网页正文"],
            },
        }}
    })


def test_alias_pattern_lifts_family_over_unrelated():
    """中文提问命中整族别名 → 该族工具胜过描述更长但无关的工具。

    这是缺陷 A 的核心回归: 无别名时排序等价于「描述长度」, 长描述的无用
    工具会挤掉真正需要的工具。
    """
    sel = _alias_selector(top_n=1)
    tools = [
        # 无关但描述极长(旧行为下必然胜出)
        _tool("mcp__other__event_list", "x" * 400),
        _tool("mcp__mempalace__mempalace_search", "semantic search"),
        _tool("mcp__Searchpin__web_fetch", "fetch url"),
    ]
    selected = sel.select(tools, "帮我回忆一下上次说的那件事")
    assert [t.name for t in selected] == ["mcp__mempalace__mempalace_search"]


def test_alias_exact_outranks_pattern():
    """精确点名权重(1.0) 高于整族通配(0.6) —— 族内不再退化成按长度排。"""
    sel = _alias_selector(top_n=1)
    tools = [
        # 同族内描述更长, 若只靠整族命中会赢
        _tool("mcp__mempalace__mempalace_search", "y" * 300),
        _tool("mcp__mempalace__mempalace_kg_query", "kg query"),
    ]
    selected = sel.select(tools, "我的持仓情况怎么样")
    assert [t.name for t in selected] == ["mcp__mempalace__mempalace_kg_query"]


def test_alias_absent_keeps_english_token_channel():
    """英文提问仍走原 token 重叠通道(别名不替代它, 零回归)。"""
    sel = ToolSelector({"tools": {"tool_selection": {
        "enabled": True, "top_n": 1, "min_pool_size": 1,
        "keyword_aliases": {"mcp__mempalace__*": ["记忆"]},
    }}})
    tools = [
        _tool("mcp__other__noise", "z" * 400),
        _tool("mcp__mempalace__mempalace_search", "semantic search memory drawer"),
    ]
    selected = sel.select(tools, "semantic search memory drawer")
    assert [t.name for t in selected] == ["mcp__mempalace__mempalace_search"]


def test_alias_empty_config_is_noop():
    """未配置别名 → 行为与旧版一致(不抛错, 不影响排序)。"""
    sel = ToolSelector({"tools": {"tool_selection": {
        "enabled": True, "top_n": 2, "min_pool_size": 1,
    }}})
    tools = [_tool(f"t{i}") for i in range(10)]
    assert len(sel.select(tools, "任意中文提问")) <= 2


# ---------------------------------------------------------------------------
# 2026-11-01(缺陷 B): 使用计数提升为会话级
# 背景: ReactLoop 每条用户消息新建 → ToolSelector 随之新建, _usage 每轮清零,
# 而 record_usage 发生在 select 之后 → 打分时永远是空 Counter。
# ---------------------------------------------------------------------------


def test_session_usage_shared_across_selector_instances():
    """同 session_id 的两个实例共享计数 —— 跨轮累积真正生效。"""
    clear_session_usage()
    try:
        cfg = {"tools": {"tool_selection": {
            "enabled": True, "top_n": 1, "min_pool_size": 1}}}
        first = ToolSelector(cfg, session_id=9527)
        first.record_usage("tool_a")
        first.record_usage("tool_a")
        # 下一轮新建实例(模拟 ReactLoop 重建) —— 计数应仍在
        second = ToolSelector(cfg, session_id=9527)
        tools = [_tool("tool_a", "alpha"), _tool("tool_b", "b" * 300)]
        assert [t.name for t in second.select(tools, "无关键词查询")] == ["tool_a"]
    finally:
        clear_session_usage()


def test_session_usage_isolated_between_sessions():
    """不同会话互不串味。"""
    clear_session_usage()
    try:
        cfg = {"tools": {"tool_selection": {
            "enabled": True, "top_n": 1, "min_pool_size": 1}}}
        s1 = ToolSelector(cfg, session_id=1)
        for _ in range(3):
            s1.record_usage("tool_a")
        s2 = ToolSelector(cfg, session_id=2)
        tools = [_tool("tool_a", "alpha"), _tool("tool_b", "b" * 300)]
        # 会话 2 无使用记录 → 退化按描述长度, tool_b 胜出
        assert [t.name for t in s2.select(tools, "无关键词查询")] == ["tool_b"]
    finally:
        clear_session_usage()


def test_no_session_id_keeps_instance_scope():
    """不传 session_id(测试/兼容路径) → 退回实例级计数, 与旧行为一致。"""
    cfg = {"tools": {"tool_selection": {
        "enabled": True, "top_n": 1, "min_pool_size": 1}}}
    a = ToolSelector(cfg)
    a.record_usage("tool_a")
    b = ToolSelector(cfg)  # 新实例不带旧计数
    tools = [_tool("tool_a", "alpha"), _tool("tool_b", "b" * 300)]
    assert [t.name for t in b.select(tools, "无关键词查询")] == ["tool_b"]
