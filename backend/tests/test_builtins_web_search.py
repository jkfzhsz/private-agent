"""测试 web_search 内置工具。"""
from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from private_agent.tools.builtins.web_search import web_search_handler
from private_agent.tools.defs import ToolResult


class TestWebSearch:
    """web_search 工具:HTTP 搜索 API 封装。"""

    async def test_search_returns_results(self, monkeypatch) -> None:
        # 2026-08-15 修复: 显式锁定 bing 后端 —— _pick_backend 读
        # env > config.yaml > duckduckgo, 全量顺序下 config_runtime 可能
        # 残留其他 backend, 导致 mock(只配 bing HTML)走 duckduckgo JSON
        # 分支 → output 为 MagicMock。测试自包含, 不依赖全局默认。
        monkeypatch.setenv("PA_WEB_SEARCH_BACKEND", "bing")
        # 默认后端已是 bing(908ee2e 后 PA_WEB_SEARCH_BACKEND=bing):
        # mock 需提供 bing HTML(.text) 而非 duckduckgo JSON(.json)
        bing_html = (
            '<li class="b_algo">'
            '<h2><a href="https://en.wikipedia.org/wiki/Artificial_intelligence">'
            "Artificial intelligence</a></h2>"
            "<p>AI is artificial intelligence</p></li>"
        )
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.text = bing_html
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.get.return_value = mock_response

        with patch("private_agent.tools.builtins.web_search.httpx.AsyncClient", return_value=mock_client):
            result = await web_search_handler({"query": "artificial intelligence"})
            assert result.error is None, result.error
            assert "AI" in result.output

    async def test_empty_query_raises(self) -> None:
        result = await web_search_handler({"query": ""})
        assert result.error is not None

    async def test_api_error_returns_error(self) -> None:
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.get.side_effect = Exception("API timeout")

        with patch("private_agent.tools.builtins.web_search.httpx.AsyncClient", return_value=mock_client):
            result = await web_search_handler({"query": "test"})
            assert result.error is not None


# ---------------------------------------------------------------------------
# 2026-10-27: 有序后端链 + DeepSeek Search API 后端
#
# 背景: .env 的 PA_WEB_SEARCH_BACKEND=bing 覆盖了 config, 而 bing HTML 解析
# 已退化(不同 query 返回逐字节相同结果), 导致搜索结果串号 → 模型反复重试 →
# 触发工具死循环误判。DeepSeek 官方 2026-10-17 上线独立 Search API
# (api.deepseek.com/v1/tools/search, 与模型共用同一密钥), 作为第二顺位后端。
# ---------------------------------------------------------------------------

_DEEPSEEK_BODY = {
    "results": [
        {
            "title": "苏果超市三十周年",
            "url": "https://example.com/a",
            "snippet": "苏果已完成超百家门店系统性升级",
            "summary": "2026 年华润万家旗下苏果超市迎来成立 30 周年。",
            "date": "2026-07-14T00:00:00Z",
            "authority": 3,
            "rerank_score": 1.64,
        }
    ]
}


def _mock_post_client(payload: dict, status_code: int = 200) -> AsyncMock:
    """构造只支持 .post() 的 httpx.AsyncClient mock。"""
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = str(payload)
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post.return_value = resp
    return client


class TestBackendChain:
    """有序后端链: 逐项降级, 任一成功即返回。"""

    async def test_pick_backends_prefers_new_chain_env(self, monkeypatch) -> None:
        """PA_WEB_SEARCH_BACKENDS(逗号分隔) 优先级最高。"""
        from private_agent.tools.builtins.web_search import _pick_backends

        monkeypatch.setenv("PA_WEB_SEARCH_BACKENDS", "searchpin, deepseek ,bing")
        monkeypatch.setenv("PA_WEB_SEARCH_BACKEND", "duckduckgo")
        assert _pick_backends() == ["searchpin", "deepseek", "bing"]

    async def test_pick_backends_falls_back_to_single_env(self, monkeypatch) -> None:
        """旧单值 PA_WEB_SEARCH_BACKEND 仍生效(零回归)。"""
        from private_agent.tools.builtins.web_search import _pick_backends

        monkeypatch.delenv("PA_WEB_SEARCH_BACKENDS", raising=False)
        monkeypatch.setenv("PA_WEB_SEARCH_BACKEND", "bing")
        assert _pick_backends() == ["bing"]

    async def test_backend_chain_falls_back_on_failure(self, monkeypatch) -> None:
        """首后端失败 → 自动降级到下一后端。"""
        monkeypatch.setenv("PA_WEB_SEARCH_BACKENDS", "deepseek,duckduckgo")
        monkeypatch.setenv("PA_DEEPSEEK_API_KEY", "sk-fake")

        ddg_client = AsyncMock()
        ddg_client.__aenter__.return_value = ddg_client
        ddg_resp = MagicMock()
        ddg_resp.json.return_value = {
            "AbstractText": "DuckDuckGo 兜底摘要",
            "AbstractSource": "Wikipedia",
        }
        ddg_client.get.return_value = ddg_resp

        ds_client = AsyncMock()
        ds_client.__aenter__.return_value = ds_client
        ds_client.post.side_effect = Exception("deepseek down")

        with patch(
            "private_agent.tools.builtins.web_search.httpx.AsyncClient",
            side_effect=[ds_client, ddg_client],
        ):
            result = await web_search_handler({"query": "test"})
        assert result.error is None, result.error
        assert "DuckDuckGo 兜底摘要" in result.output
        ds_client.post.assert_awaited()

    async def test_backend_chain_all_failed_reports_each(self, monkeypatch) -> None:
        """全链失败 → error 里含每个后端的失败原因(便于定位)。"""
        monkeypatch.setenv("PA_WEB_SEARCH_BACKENDS", "deepseek,duckduckgo")

        bad = AsyncMock()
        bad.__aenter__.return_value = bad
        bad.post.side_effect = Exception("ds boom")
        bad.get.side_effect = Exception("ddg boom")

        with patch(
            "private_agent.tools.builtins.web_search.httpx.AsyncClient",
            return_value=bad,
        ):
            result = await web_search_handler({"query": "test"})
        assert result.error is not None
        assert "deepseek" in result.error.lower()
        assert "duckduckgo" in result.error.lower()


def _patch_searchpin_mcp(raw_output: str):
    """把 Searchpin MCP 调用打桩到「工具层」, 让 _search_searchpin 的质量门
    逻辑真实执行(而不是被 mock 掉)。"""
    fake_tool = MagicMock()
    fake_tool.name = "mcp__Searchpin__web_search"
    fake_tool.handler = AsyncMock(return_value=ToolResult(output=raw_output))
    fake_mgr = MagicMock()
    fake_mgr.get_tools = AsyncMock(return_value=[fake_tool])
    return (
        patch(
            "private_agent.tools.builtins.mcp_config_manager."
            "_wrap_merged_mcp_cfg",
            new=AsyncMock(return_value={"servers": [{"id": "Searchpin"}]}),
        ),
        patch(
            "private_agent.tools.mcp_tools.get_mcp_manager",
            return_value=fake_mgr,
        ),
    )


class TestSearchpinQualityGate:
    """Searchpin 结果质量门: 摘要全空 → 视为不可用, 继续降级。

    证据(2026-10-27 实测): Searchpin 走 baidu/bing_cn 时, 首条结果的
    snippet/content 常为空(仅 title+url+rerank_score), 而 rerank 第一的
    还可能完全跑题(查"追觅扫地机器人份额"返回苏州旅游景点)。无摘要的
    结果对模型是负价值 —— 会诱导模型反复重搜(工具死循环的温床)。
    """

    def test_format_parses_json_to_readable_text(self) -> None:
        from private_agent.tools.builtins.web_search import _format_searchpin_output

        raw = (
            '{"results": ['
            '{"title": "苏果三十周年", "url": "https://a.com/x", '
            '"snippet": "苏果已完成超百家门店升级", "content": ""},'
            '{"title": "无摘要条目", "url": "https://b.com/y", '
            '"snippet": "", "content": ""}'
            "]}"
        )
        text, with_summary, total = _format_searchpin_output(raw)
        assert total == 2
        assert with_summary == 1
        assert "苏果三十周年" in text
        assert "https://a.com/x" in text
        assert "超百家门店升级" in text
        # 格式化后不应再残留 JSON 键名噪声
        assert "_rerank_score" not in text

    def test_format_non_json_returns_raw(self) -> None:
        from private_agent.tools.builtins.web_search import _format_searchpin_output

        text, with_summary, total = _format_searchpin_output("纯文本结果")
        assert text == "纯文本结果"
        assert total == 0

    def test_format_empty_results(self) -> None:
        from private_agent.tools.builtins.web_search import _format_searchpin_output

        text, with_summary, total = _format_searchpin_output('{"results": []}')
        assert text == ""
        assert total == 0

    async def test_all_empty_snippet_triggers_fallback(self, monkeypatch) -> None:
        """Searchpin 返回结果但摘要全空 → 降级到 DeepSeek。"""
        monkeypatch.setenv("PA_WEB_SEARCH_BACKENDS", "searchpin,deepseek")
        monkeypatch.setenv("PA_DEEPSEEK_API_KEY", "sk-fake")

        empty_summary_out = (
            '{"results": [{"title": "条目A", "url": "https://a.com", '
            '"snippet": "", "content": ""}]}'
        )
        p1, p2 = _patch_searchpin_mcp(empty_summary_out)
        with p1, p2, patch(
            "private_agent.tools.builtins.web_search._search_deepseek",
            new=AsyncMock(
                return_value=ToolResult(output="DeepSeek 结果: 苏果门店 1200 家")
            ),
        ) as ds:
            result = await web_search_handler({"query": "苏果 门店"})
        assert result.error is None, result.error
        assert "DeepSeek 结果" in result.output
        ds.assert_awaited()

    async def test_usable_snippet_keeps_searchpin(self, monkeypatch) -> None:
        """有摘要 → 直接用 Searchpin, 不调用 DeepSeek。"""
        monkeypatch.setenv("PA_WEB_SEARCH_BACKENDS", "searchpin,deepseek")

        good_out = (
            '{"results": [{"title": "条目A", "url": "https://a.com", '
            '"snippet": "有效摘要内容", "content": ""}]}'
        )
        p1, p2 = _patch_searchpin_mcp(good_out)
        with p1, p2, patch(
            "private_agent.tools.builtins.web_search._search_deepseek",
            new=AsyncMock(return_value=ToolResult(output="不该被调用")),
        ) as ds:
            result = await web_search_handler({"query": "苏果 门店"})
        assert "有效摘要内容" in result.output
        ds.assert_not_awaited()

    async def test_zero_results_triggers_fallback(self, monkeypatch) -> None:
        monkeypatch.setenv("PA_WEB_SEARCH_BACKENDS", "searchpin,deepseek")
        monkeypatch.setenv("PA_DEEPSEEK_API_KEY", "sk-fake")

        p1, p2 = _patch_searchpin_mcp('{"results": []}')
        with p1, p2, patch(
            "private_agent.tools.builtins.web_search._search_deepseek",
            new=AsyncMock(return_value=ToolResult(output="DeepSeek 兜底")),
        ):
            result = await web_search_handler({"query": "x"})
        assert "DeepSeek 兜底" in result.output


class TestDeepSeekBackend:
    """DeepSeek Search API 后端(api.deepseek.com/v1/tools/search)。"""

    async def test_returns_parsed_results(self, monkeypatch) -> None:
        monkeypatch.setenv("PA_WEB_SEARCH_BACKENDS", "deepseek")
        monkeypatch.setenv("PA_DEEPSEEK_API_KEY", "sk-fake")
        client = _mock_post_client(_DEEPSEEK_BODY)

        with patch(
            "private_agent.tools.builtins.web_search.httpx.AsyncClient",
            return_value=client,
        ):
            result = await web_search_handler({"query": "苏果超市 门店"})
        assert result.error is None, result.error
        assert "苏果超市三十周年" in result.output
        assert "https://example.com/a" in result.output
        # 请求体契约: count 上限 + need_content 默认 false(省 token)
        kwargs = client.post.await_args.kwargs
        assert kwargs["json"]["query"] == "苏果超市 门店"
        assert 1 <= kwargs["json"]["count"] <= 50
        assert kwargs["json"]["need_content"] is False

    async def test_missing_key_returns_actionable_error(self, monkeypatch) -> None:
        """无 key → 明确可执行的错误提示(不静默返回空)。"""
        monkeypatch.setenv("PA_WEB_SEARCH_BACKENDS", "deepseek")
        monkeypatch.delenv("PA_DEEPSEEK_API_KEY", raising=False)
        # 清掉所有 provider 名风格的 key(如 PA_DEEPSEEK-V4-FLASH_API_KEY)
        for k in list(os.environ):
            if k.startswith("PA_") and "DEEPSEEK" in k and k.endswith("_API_KEY"):
                monkeypatch.delenv(k, raising=False)

        result = await web_search_handler({"query": "test"})
        assert result.error is not None
        assert "PA_DEEPSEEK_API_KEY" in result.error

    async def test_non_200_raises_with_status(self, monkeypatch) -> None:
        monkeypatch.setenv("PA_WEB_SEARCH_BACKENDS", "deepseek")
        monkeypatch.setenv("PA_DEEPSEEK_API_KEY", "sk-fake")
        client = _mock_post_client({"error": "bad"}, status_code=402)

        with patch(
            "private_agent.tools.builtins.web_search.httpx.AsyncClient",
            return_value=client,
        ):
            result = await web_search_handler({"query": "test"})
        assert result.error is not None
        assert "402" in result.error

    async def test_key_candidates_prefer_provider_over_plain_name(self, monkeypatch) -> None:
        """P1(2026-10-31 复验发现): provider 形态 key 必须排在裸标准名之前。

        裸标准名 PA_DEEPSEEK_API_KEY 常被 .env 写成第三方中转 key(sk_tr_…),
        官方 Search API 对它必然 401; 官方 key 由 _restore_keys_from_runtime
        从 config_runtime 解密后写入 **provider 形态**变量(如
        PA_DEEPSEEK-V4-FLASH_API_KEY)。原实现把裸名排前面 → 官方 key 永远取
        不到 → 降级链第二级是空壳。
        """
        from private_agent.tools.builtins.web_search import _deepseek_key_candidates

        for k in list(os.environ):
            if k.startswith("PA_") and "DEEPSEEK" in k and k.endswith("_API_KEY"):
                monkeypatch.delenv(k, raising=False)
        monkeypatch.setenv("PA_DEEPSEEK_API_KEY", "sk_tr_transit")
        monkeypatch.setenv("PA_DEEPSEEK-V4-FLASH_API_KEY", "sk-official")

        cands = _deepseek_key_candidates()
        assert cands[0] == ("sk-official", "PA_DEEPSEEK-V4-FLASH_API_KEY")
        assert ("sk_tr_transit", "PA_DEEPSEEK_API_KEY") in cands
        assert cands.index(("sk-official", "PA_DEEPSEEK-V4-FLASH_API_KEY")) < cands.index(
            ("sk_tr_transit", "PA_DEEPSEEK_API_KEY")
        )

    async def test_401_on_first_candidate_retries_next(self, monkeypatch) -> None:
        """P1: 首个候选 key 401 时自动换下一个, 而不是直接失败。"""
        monkeypatch.setenv("PA_WEB_SEARCH_BACKENDS", "deepseek")
        for k in list(os.environ):
            if k.startswith("PA_") and "DEEPSEEK" in k and k.endswith("_API_KEY"):
                monkeypatch.delenv(k, raising=False)
        # 官方形态 key 失效(401), 裸名兜底可用(200)
        monkeypatch.setenv("PA_DEEPSEEK-V4-FLASH_API_KEY", "sk-bad")
        monkeypatch.setenv("PA_DEEPSEEK_API_KEY", "sk-good")

        resp_401 = MagicMock()
        resp_401.status_code = 401
        resp_401.text = '{"error":"Authentication Fails"}'
        resp_401.json.return_value = {}
        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.text = "ok"
        resp_200.json.return_value = _DEEPSEEK_BODY

        client = AsyncMock()
        client.__aenter__.return_value = client
        client.post.side_effect = [resp_401, resp_200]

        with patch(
            "private_agent.tools.builtins.web_search.httpx.AsyncClient",
            return_value=client,
        ):
            result = await web_search_handler({"query": "苏果超市 门店"})

        assert result.error is None, result.error
        assert client.post.await_count == 2, "应在 401 后换第二个候选 key 重试"
        second_headers = client.post.await_args_list[-1].kwargs["headers"]
        assert second_headers["Authorization"] == "Bearer sk-good"
        assert "搜索来源: DeepSeek Search" in result.output

    async def test_all_candidates_401_reports_tried_sources(self, monkeypatch) -> None:
        """P1: 全部候选都鉴权失败时, 错误信息要列出试过的来源, 便于定位。"""
        monkeypatch.setenv("PA_WEB_SEARCH_BACKENDS", "deepseek")
        for k in list(os.environ):
            if k.startswith("PA_") and "DEEPSEEK" in k and k.endswith("_API_KEY"):
                monkeypatch.delenv(k, raising=False)
        monkeypatch.setenv("PA_DEEPSEEK-V4-FLASH_API_KEY", "sk-bad1")
        monkeypatch.setenv("PA_DEEPSEEK_API_KEY", "sk-bad2")

        resp_401 = MagicMock()
        resp_401.status_code = 401
        resp_401.text = '{"error":"Authentication Fails"}'
        resp_401.json.return_value = {}

        client = AsyncMock()
        client.__aenter__.return_value = client
        client.post.return_value = resp_401

        with patch(
            "private_agent.tools.builtins.web_search.httpx.AsyncClient",
            return_value=client,
        ):
            result = await web_search_handler({"query": "test"})

        assert result.error is not None
        assert "401" in result.error
        assert "2 个候选 key" in result.error
        assert "PA_DEEPSEEK-V4-FLASH_API_KEY" in result.error
        assert client.post.await_count == 2