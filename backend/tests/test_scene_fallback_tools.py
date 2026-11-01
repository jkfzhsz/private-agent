"""P0 兜底工具装配 —— 场景会话补 mcp_browse(2026-11-01)。

背景(docs/assess-2026-11-01-anchor-slimming.md 第五节 P0):
场景会话(子瞻/白圭/清和)此前没有任何「把工具装回来」的通道 ——
MCP_MANAGER_TOOLS 只在 monitor 装配, 而选择器一旦让某工具落选、或某 server
未装配, 模型就永久看不见它(代码里无 tool_discover 机制)。

本测试只验证装配函数的幂等与边界, 不连 DB。
"""

from __future__ import annotations

from private_agent.main import _ensure_scene_fallback_tools
from private_agent.tools.builtins.mcp_config_manager import MCP_BROWSE_TOOL
from private_agent.tools.defs import ToolDef


async def _noop(args: dict):  # noqa: ANN001
    return None


def _tool(name: str) -> ToolDef:
    return ToolDef(
        name=name,
        description="",
        parameters_schema={"type": "object", "properties": {}},
        handler=_noop,
    )


def test_appends_mcp_browse_when_absent():
    tools = [_tool("code_execution"), _tool("mcp__mempalace__mempalace_search")]
    result = _ensure_scene_fallback_tools(tools)
    assert [t.name for t in result][-1] == "mcp_browse"
    assert len(result) == 3


def test_idempotent_when_present():
    """已在池中 → 不重复追加(装配可能被多次调用)。"""
    tools = [_tool("code_execution"), MCP_BROWSE_TOOL]
    result = _ensure_scene_fallback_tools(tools)
    assert len(result) == 2
    assert sum(1 for t in result if t.name == "mcp_browse") == 1


def test_empty_pool_still_gets_browse():
    result = _ensure_scene_fallback_tools([])
    assert [t.name for t in result] == ["mcp_browse"]


def test_does_not_mutate_input_list():
    """返回新列表, 不改原列表(调用方可能持有 frozen_tools 引用)。"""
    tools = [_tool("code_execution")]
    _ensure_scene_fallback_tools(tools)
    assert [t.name for t in tools] == ["code_execution"]


def test_does_not_leak_config_write_tools():
    """只放 mcp_browse —— 不得顺带放开 mcp_server_add(改配置的写操作)。"""
    result = _ensure_scene_fallback_tools([])
    names = {t.name for t in result}
    assert "mcp_server_add" not in names
    assert "mcp_server_list" not in names
