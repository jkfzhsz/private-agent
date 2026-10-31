"""2026-10-27: MCP 工具发现超时从 server 配置派生。

背景(实测证据): Searchpin MCP 内含 embedding 重排模型, 进程冷启动时
`discover_tools` 实测 6.75s; office 场景并发装配 9 个 server 时首轮 **9.8s**,
而 `_load_server_tools` 的 `asyncio.wait_for(..., timeout=10)` 是硬编码 ——
余量仅 0.2s, 任何波动(杀软扫描/磁盘抖动)都会导致 Searchpin 静默装配失败,
模型随即退化到已退化的 builtin web_search(bing HTML 解析)。

修复: 超时从 server 配置的 timeout_sec 派生并 clamp 到 [15, 30]。
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from private_agent.tools.mcp_tools import MCPToolManager


class _FakeClient:
    """最小 MCPClient 替身(connected + discover_tools)。"""

    def __init__(self, tools=None) -> None:
        self.connected = True
        self._tools = tools or []

    async def discover_tools(self):
        return self._tools


class TestDiscoverTimeoutResolution:
    """_discover_timeout: 从 server 配置派生, clamp 到 [15, 30]。"""

    def test_default_when_missing(self) -> None:
        mgr = MCPToolManager()
        assert mgr._discover_timeout({}) == 25.0

    def test_default_when_not_a_number(self) -> None:
        mgr = MCPToolManager()
        assert mgr._discover_timeout({"timeout_sec": "abc"}) == 25.0

    def test_clamped_to_upper_bound(self) -> None:
        """server 配 60s(Searchpin 现状) → clamp 到 30s, 不无限等。"""
        mgr = MCPToolManager()
        assert mgr._discover_timeout({"timeout_sec": 60.0}) == 30.0

    def test_clamped_to_lower_bound(self) -> None:
        """server 配 3s → 抬到 15s, 保证冷启动有足够余量。"""
        mgr = MCPToolManager()
        assert mgr._discover_timeout({"timeout_sec": 3.0}) == 15.0

    def test_passthrough_within_range(self) -> None:
        mgr = MCPToolManager()
        assert mgr._discover_timeout({"timeout_sec": 20.0}) == 20.0

    def test_none_value_uses_default(self) -> None:
        mgr = MCPToolManager()
        assert mgr._discover_timeout({"timeout_sec": None}) == 25.0


class TestLoadServerToolsUsesDerivedTimeout:
    """_load_server_tools 必须把派生出的超时传给 wait_for(而非硬编码 10)。"""

    async def test_wait_for_receives_derived_timeout(self) -> None:
        mgr = MCPToolManager()
        client = _FakeClient(tools=[])

        captured: dict = {}
        real_wait_for = __import__("asyncio").wait_for

        async def _spy(coro, timeout=None, **kw):
            captured["timeout"] = timeout
            return await real_wait_for(coro, timeout=timeout, **kw)

        svc = {"id": "Searchpin", "timeout_sec": 60.0, "type": "stdio"}
        with patch.object(mgr, "_get_client", AsyncMock(return_value=client)), \
                patch("private_agent.tools.mcp_tools.asyncio.wait_for",
                      side_effect=_spy):
            await mgr._load_server_tools(svc)

        # 60s 配置 → clamp 到 30, 不再是硬编码 10
        assert captured["timeout"] == 30.0

    async def test_discover_failure_returns_empty_list(self) -> None:
        """发现失败(抛异常/超时) → 返回 [] 而不是炸掉整个装配。"""
        mgr = MCPToolManager()
        client = MagicMock()
        client.connected = True
        client.discover_tools = AsyncMock(side_effect=TimeoutError("slow"))

        with patch.object(mgr, "_get_client", AsyncMock(return_value=client)):
            out = await mgr._load_server_tools({"id": "flaky", "timeout_sec": 20})
        assert out == []
        # 失败不写缓存 —— 下次装配会重试(而不是永久空)
        assert "flaky" not in mgr._tools_cache

    async def test_not_connected_returns_empty(self) -> None:
        mgr = MCPToolManager()
        client = MagicMock()
        client.connected = False

        with patch.object(mgr, "_get_client", AsyncMock(return_value=client)):
            out = await mgr._load_server_tools({"id": "down"})
        assert out == []
