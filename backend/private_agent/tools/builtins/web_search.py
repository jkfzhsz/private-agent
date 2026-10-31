"""web_search 内置工具: 多后端网络搜索(有序降级链)。

后端链选择(优先级):
1. 环境变量 `PA_WEB_SEARCH_BACKENDS`(逗号分隔有序链, 如 "searchpin,deepseek,bing")
2. 环境变量 `PA_WEB_SEARCH_BACKEND`(旧单值, 兼容保留)
3. config.yaml `tools.web_search.backends`(有序列表)
4. config.yaml `tools.web_search.backend`(旧单值)
5. 兜底 duckduckgo

可用后端:
- searchpin:  Searchpin MCP 的 web_search(需该 MCP server 已配置/可连, 多引擎+嵌入重排)
- deepseek:   DeepSeek 官方 Search API(2026-10-17 上线, 与模型共用同一密钥,
              5 元/千次成功请求, 返回 title/url/snippet/summary/authority/rerank_score)
- bocha:      博查 BochaAI(需 PA_BOCHA_API_KEY, bochaai.com 免费注册)
- bing:       Bing 搜索结果页 HTML 解析(无需 key; 解析已退化, 仅作末位兜底)
- duckduckgo: DuckDuckGo Instant Answer API(无需 key)

链语义: 按序尝试, 第一个返回非空结果的后端胜出; 全链失败时聚合各后端错误一并返回
(便于定位是哪一层挂了, 而非笼统 "search failed")。
"""
from __future__ import annotations

import asyncio
import html as _html
import os
import re
import urllib.parse

import httpx

from private_agent.security.ssrf import SSRFBlockedError
from private_agent.tools.defs import ToolDef, ToolResult

__all__ = ["web_search_handler", "WEB_SEARCH_TOOL"]

_TIMEOUT = httpx.Timeout(20.0)
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 阶段二批次 2: 搜索后端固定域名白名单(防御式——URL 目前硬编码,
# 显式白名单防止未来参数化引入 SSRF)
_WEB_SEARCH_ALLOWED_HOSTS = {
    "api.duckduckgo.com",
    "api.bochaai.com",
    "www.bing.com",
    "api.deepseek.com",
}

# Searchpin MCP server 的 id(config 里的 tools.mcp.servers[].id)
_SEARCHPIN_SERVER_ID = "Searchpin"


def _check_search_endpoint(url: str) -> None:
    """校验搜索后端 URL 域名在白名单内, 否则拒绝。"""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host not in _WEB_SEARCH_ALLOWED_HOSTS:
        raise SSRFBlockedError(f"search endpoint host '{host}' not allowed")


def _pick_backends() -> list[str]:
    """返回有序后端链(env 链 > env 单值 > config 链 > config 单值 > duckduckgo)。"""
    chain_env = os.environ.get("PA_WEB_SEARCH_BACKENDS", "")
    if chain_env.strip():
        return [b.strip().lower() for b in chain_env.split(",") if b.strip()]

    single_env = os.environ.get("PA_WEB_SEARCH_BACKEND", "").strip()
    if single_env:
        return [single_env.lower()]

    try:
        from private_agent.config import loader

        cfg = loader.load_config()
        ws = (cfg.get("tools", {}) or {}).get("web_search", {}) or {}
        chain = ws.get("backends")
        if isinstance(chain, list) and chain:
            parsed = [str(b).strip().lower() for b in chain if str(b).strip()]
            if parsed:
                return parsed
        single = str(ws.get("backend") or "").strip().lower()
        if single:
            return [single]
    except Exception:  # noqa: BLE001
        pass
    return ["duckduckgo"]


def _pick_backend() -> str:
    """返回链首后端名(兼容旧调用方/测试)。"""
    chain = _pick_backends()
    return chain[0] if chain else "duckduckgo"


def _web_search_cfg() -> dict:
    """读取 tools.web_search 配置段(失败返回空 dict)。"""
    try:
        from private_agent.config import loader

        cfg = loader.load_config()
        return ((cfg.get("tools", {}) or {}).get("web_search", {}) or {})
    except Exception:  # noqa: BLE001
        return {}


async def web_search_handler(args: dict) -> ToolResult:
    """执行网络搜索(有序后端链, 逐项降级)。"""
    query = str(args.get("query", "")).strip()
    if not query:
        return ToolResult(output="", error="No query provided")

    chain = _pick_backends()
    errors: list[str] = []
    for backend in chain:
        try:
            res = await _run_backend(backend, query, args)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{backend}: {type(e).__name__}: {e}")
            continue
        if res is not None:
            if res.error:
                errors.append(f"{backend}: {res.error}")
                continue
            return res
        errors.append(f"{backend}: unknown backend(未实现)")
    joined = "\n  ".join(errors) if errors else "(无后端可尝试)"
    return ToolResult(
        output="",
        error=(
            f"Search failed for all backends {chain}:\n  {joined}\n"
            "提示: 可在 config.yaml tools.web_search.backends 配置后端链, 或用环境变量 "
            "PA_WEB_SEARCH_BACKENDS(如 'searchpin,deepseek,bing')。"
            "DeepSeek Search 需 PA_DEEPSEEK_API_KEY(与模型共用同一密钥)。"
        ),
    )


async def _run_backend(backend: str, query: str, args: dict) -> ToolResult | None:
    """执行单个后端; 未实现的后端返回 None。"""
    if backend == "searchpin":
        return await _search_searchpin(query, args)
    if backend == "deepseek":
        return await _search_deepseek(query, args)
    if backend == "bocha":
        return await _search_bocha(query)
    if backend == "bing":
        return await _search_bing(query)
    if backend == "duckduckgo":
        return await _search_duckduckgo(query)
    return None


# ---------------------------------------------------------------------------
# searchpin: 复用 Searchpin MCP 的 web_search(多引擎 + 嵌入重排)
# ---------------------------------------------------------------------------


async def _search_searchpin(query: str, args: dict) -> ToolResult:
    """调用 Searchpin MCP 的 web_search 工具, 并把结果格式化为可读文本。

    设计说明: 不改 MCP 工具本身, 只在 web_search 的链首复用同一能力 ——
    避免"模型在 web_search 与 mcp__Searchpin__web_search 之间二选一"的
    不确定性(2026-10-27: 同一会话 4 次全选 builtin, 而 builtin 的 bing
    后端已退化 → 串号结果 → 模型重试 → 触发工具死循环误判)。
    """
    from private_agent.tools.builtins.mcp_config_manager import _wrap_merged_mcp_cfg
    from private_agent.tools.mcp_tools import get_mcp_manager

    merged = await _wrap_merged_mcp_cfg()
    servers = merged.get("servers") or []
    if not any((s.get("id") or s.get("name")) == _SEARCHPIN_SERVER_ID
               for s in servers):
        return ToolResult(output="", error="Searchpin MCP 未配置")

    cfg = {"tools": {"mcp": {"servers": servers}}}
    try:
        # 装配超时护栏: Searchpin 冷启动(含 embedding 模型加载)实测 9.8s,
        # 若再叠加搜索耗时(实测 3~14s)会逼近 config 的 web_search 30s 外圈
        # 超时。超过 12s 直接放弃本后端, 交给链上的 deepseek(0.7s) ——
        # 宁可这次不用 Searchpin, 也不要让整轮工具调用超时。
        tools = await asyncio.wait_for(
            get_mcp_manager().get_tools(cfg, [_SEARCHPIN_SERVER_ID]), timeout=12.0
        )
    except Exception as e:  # noqa: BLE001
        return ToolResult(
            output="",
            error=f"Searchpin 装配超时/失败({type(e).__name__})",
        )
    handler = None
    for t in tools:
        if t.name.endswith("__web_search"):
            handler = t.handler
            break
    if handler is None:
        return ToolResult(
            output="",
            error="Searchpin MCP 未装配(连接失败或工具发现超时)",
        )
    # 透传模型给的内联参数; max_results 上限 20(MCP 工具 schema 约束)
    try:
        want = int(args.get("max_results") or 8)
    except (TypeError, ValueError):
        want = 8
    sp_args: dict = {"query": query, "max_results": max(1, min(20, want))}
    if args.get("freshness"):
        sp_args["freshness"] = args["freshness"]
    if args.get("topic"):
        sp_args["topic"] = args["topic"]

    res = await handler(sp_args)
    err = getattr(res, "error", "") or ""
    if err:
        return ToolResult(output="", error=err)

    text, with_summary, total = _format_searchpin_output(
        getattr(res, "output", "") or ""
    )
    if total == 0 or not text:
        return ToolResult(output="", error="Searchpin 返回 0 条结果")
    # 质量门(2026-10-27 实测依据): Searchpin 走 baidu/bing_cn 时摘要常为空,
    # 仅 title+url 的结果对模型是负价值 —— 会诱导模型反复重搜(死循环温床)。
    # 全部无摘要 → 视为该后端本轮不可用, 交给链上下一个后端。
    if with_summary == 0:
        return ToolResult(
            output="",
            error=f"Searchpin 返回 {total} 条结果但摘要全空(质量不达标)",
        )
    return ToolResult(output=text)


def _format_searchpin_output(raw: str) -> tuple[str, int, int]:
    """把 Searchpin 的 JSON 结果格式化为可读文本。

    Returns:
        (格式化文本, 有摘要的条数, 总条数)。非 JSON / 空结果时
        total=0(调用方据此判断"无结果")。
    """
    import json as _json

    try:
        data = _json.loads(raw)
    except (ValueError, TypeError):
        return raw.strip(), 0, 0
    if not isinstance(data, dict):
        return raw.strip(), 0, 0
    results = data.get("results") or []
    if not isinstance(results, list) or not results:
        return "", 0, 0
    lines: list[str] = []
    with_summary = 0
    for it in results:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        url = str(it.get("url") or "").strip()
        snip = str(it.get("snippet") or it.get("content") or "").strip()
        snip = re.sub(r"\s+", " ", snip)
        if snip:
            with_summary += 1
            lines.append(f"- {title}\n  {url}\n  {snip[:300]}")
        else:
            lines.append(f"- {title}\n  {url}")
    if not lines:
        return "", 0, 0
    header = f"搜索来源: Searchpin(多引擎 + 嵌入重排, 共 {len(lines)} 条)\n"
    return header + "\n\n".join(lines), with_summary, len(lines)


# ---------------------------------------------------------------------------
# deepseek: DeepSeek 官方 Search API(2026-10-17 上线)
# ---------------------------------------------------------------------------

_DEEPSEEK_DEFAULT_BASE = "https://api.deepseek.com"


def _deepseek_key_candidates() -> list[tuple[str, str]]:
    """返回 DeepSeek key 候选列表(按优先级, 去重), 供依次尝试。

    2026-10-31(P1 复验发现): 原 `_deepseek_key` 只返回单个 key, 且把裸标准名
    `PA_DEEPSEEK_API_KEY` 排在扫描 `PA_*DEEPSEEK*_API_KEY` 之前。但裸标准名
    常被 .env 写成第三方中转 key(如 tokenrhythm 的 `sk_tr_…`), 官方 Search
    API 对它必然 401; 真正的官方 key 是 main._restore_keys_from_runtime 从
    config_runtime 解密后写入的 `PA_<PROVIDER>_API_KEY`(如
    PA_DEEPSEEK-V4-FLASH_API_KEY) —— 反而永远取不到, 使降级链第二级成为
    **空壳**(配置上存在, 实际必失败)。

    改为返回候选列表, 由 `_search_deepseek` 依次尝试、首个非鉴权失败的胜出。
    失败请求不计费, 代价可忽略。

    优先级:
    0. config `tools.web_search.deepseek.api_key_env` 显式指定的变量
    1. provider 形态的 `PA_*DEEPSEEK*_API_KEY`(官方 key 通常在这里)
    2. 裸标准名 `PA_DEEPSEEK_API_KEY`(可能是中转 key, 兜底)
    """
    ws = _web_search_cfg().get("deepseek", {}) or {}
    seen: set[str] = set()
    out: list[tuple[str, str]] = []

    def _push(val: str, src: str) -> None:
        val = (val or "").strip()
        if val and val not in seen:
            seen.add(val)
            out.append((val, src))

    env_name = str(ws.get("api_key_env") or "").strip()
    if env_name:
        _push(os.environ.get(env_name, ""), env_name)

    # provider 形态优先: 官方 key 由 _restore_keys_from_runtime 解密写入这里
    for k in sorted(os.environ):
        if (
            k.startswith("PA_")
            and "DEEPSEEK" in k.upper()
            and k.endswith("_API_KEY")
            and k != "PA_DEEPSEEK_API_KEY"
        ):
            _push(os.environ.get(k, ""), k)

    # 裸标准名兜底(可能指向第三方中转)
    _push(os.environ.get("PA_DEEPSEEK_API_KEY", ""), "PA_DEEPSEEK_API_KEY")
    return out


def _deepseek_key() -> tuple[str, str]:
    """取首选 key(兼容旧调用方); 新代码请用 _deepseek_key_candidates。"""
    cands = _deepseek_key_candidates()
    return cands[0] if cands else ("", "")


async def _search_deepseek(query: str, args: dict) -> ToolResult:
    """DeepSeek Search API: POST /v1/tools/search。"""
    ws = _web_search_cfg().get("deepseek", {}) or {}
    base = str(ws.get("base_url") or _DEEPSEEK_DEFAULT_BASE).rstrip("/")
    url = f"{base}/v1/tools/search"
    _check_search_endpoint(url)

    candidates = _deepseek_key_candidates()
    if not candidates:
        return ToolResult(
            output="",
            error=(
                "DeepSeek Search 需要 PA_DEEPSEEK_API_KEY(与模型共用同一密钥); "
                "可在设置页录入 deepseek provider 的 key, 或配置 "
                "tools.web_search.deepseek.api_key_env 指定变量名"
            ),
        )

    count = args.get("max_results")
    try:
        count = int(count) if count is not None else int(ws.get("count") or 8)
    except (TypeError, ValueError):
        count = 8
    count = max(1, min(50, count))

    body = {
        "query": query,
        "count": count,
        "need_content": bool(ws.get("need_content", False)),
    }
    async with httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False) as client:
        resp = None
        src = ""
        tried: list[str] = []
        # 依次尝试候选 key: 鉴权失败(401/403)且还有下一个 → 换 key 重试。
        # 这是"中转 key 遮蔽官方 key"的自愈路径(见 _deepseek_key_candidates)。
        for idx, (cand_key, cand_src) in enumerate(candidates):
            tried.append(cand_src)
            resp = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {cand_key}",
                    "Content-Type": "application/json",
                },
                json=body,
            )
            src = cand_src
            if resp.status_code in (401, 403) and idx < len(candidates) - 1:
                continue
            break
        if resp is None:
            return ToolResult(output="", error="DeepSeek Search: 无可用的 key 候选")
        if resp.status_code >= 400:
            hint = ""
            if resp.status_code in (401, 403):
                hint = (
                    f" —— 已尝试 {len(tried)} 个候选 key({', '.join(tried)});"
                    " 若其中含第三方中转 key, 请在设置页确认 deepseek provider"
                    " 用的是官方 key(base_url=api.deepseek.com)"
                )
            return ToolResult(
                output="",
                error=f"DeepSeek Search HTTP {resp.status_code}: {resp.text[:160]}{hint}",
            )
        data = resp.json()
    results = data.get("results") or []
    lines: list[str] = []
    for it in results[:count]:
        title = it.get("title") or ""
        link = it.get("url") or ""
        summary = it.get("summary") or it.get("snippet") or ""
        summary = re.sub(r"\s+", " ", str(summary)).strip()[:400]
        auth = it.get("authority")
        meta = f"  (authority={auth})" if auth is not None else ""
        lines.append(f"- {title}{meta}\n  {link}\n  {summary}")
    if not lines:
        return ToolResult(output=f"未找到与 '{query}' 相关的结果")
    header = f"搜索来源: DeepSeek Search(key={src})\n"
    return ToolResult(output=header + "\n\n".join(lines))


async def _search_duckduckgo(query: str) -> ToolResult:
    """DuckDuckGo Instant Answer API(无需 key)。"""
    _check_search_endpoint("https://api.duckduckgo.com/")
    # 2026-09-08: trust_env=False —— 不读系统代理(失效端口会让出网全失败)
    async with httpx.AsyncClient(
        timeout=_TIMEOUT, headers={"User-Agent": _UA}, trust_env=False
    ) as client:
        resp = await client.get(
            "https://api.duckduckgo.com/",
            params={"q": query, "format": "json", "no_html": "1"},
        )
        resp.raise_for_status()
        data = resp.json()
        abstract = data.get("AbstractText", "")
        source = data.get("AbstractSource", "")
        if abstract:
            text = abstract
            if source:
                text += f"\nSource: {source}"
            return ToolResult(output=text)
        # 无摘要时给出相关话题提示
        topics = data.get("RelatedTopics", [])
        names = [
            t.get("Text", "") for t in topics if isinstance(t, dict) and t.get("Text")
        ][:5]
        if names:
            return ToolResult(output=f"未找到直接摘要, 相关话题:\n- " + "\n- ".join(names))
        return ToolResult(output=f"Search results for '{query}' (no abstract available)")


async def _search_bocha(query: str) -> ToolResult:
    """博查 BochaAI 搜索 API(国内可达, 需 key)。"""
    _check_search_endpoint("https://api.bochaai.com/v1/web-search")
    key = os.environ.get("PA_BOCHA_API_KEY", "")
    if not key:
        return ToolResult(
            output="",
            error=(
                "Bocha 搜索需要 API Key: 请注册 bochaai.com(免费额度), "
                "设置环境变量 PA_BOCHA_API_KEY 后重试"
            ),
        )
    async with httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False) as client:
        resp = await client.post(
            "https://api.bochaai.com/v1/web-search",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json={"query": query, "count": 8, "summary": True},
        )
        resp.raise_for_status()
        data = resp.json()
        pages = data.get("data", {}).get("webPages", {}).get("value", [])
        lines = []
        for p in pages[:8]:
            name = p.get("name", "")
            url = p.get("url", "")
            snippet = (p.get("summary") or p.get("snippet") or "")[:220]
            lines.append(f"- {name}\n  {url}\n  {snippet}")
        if not lines:
            return ToolResult(output=f"未找到与 '{query}' 相关的结果")
        return ToolResult(output="\n\n".join(lines))


async def _search_bing(query: str) -> ToolResult:
    """Bing 搜索结果页 HTML 解析(尽力而为, 部分网络环境可能被反爬)。"""
    _check_search_endpoint("https://www.bing.com/search")
    async with httpx.AsyncClient(
        timeout=_TIMEOUT,
        follow_redirects=True,
        trust_env=False,
        headers={"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"},
    ) as client:
        resp = await client.get(
            "https://www.bing.com/search",
            params={"q": query, "setmkt": "zh-CN"},
        )
        resp.raise_for_status()
        html_text = resp.text
        if not html_text:
            return ToolResult(
                output="",
                error="Bing 返回空响应(可能被反爬), 建议切换 bocha 后端",
            )
        results: list[str] = []
        for m in re.finditer(r'<li class="b_algo".*?</li>', html_text, re.S):
            block = m.group(0)
            title_m = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
            if not title_m:
                continue
            url = _html.unescape(title_m.group(1))
            title = _strip_tags(title_m.group(2))
            snippet_m = re.search(r"<p[^>]*>(.*?)</p>", block, re.S)
            snippet = _strip_tags(snippet_m.group(1))[:200] if snippet_m else ""
            results.append(f"- {title}\n  {url}\n  {snippet}")
        if not results:
            return ToolResult(output=f"未找到与 '{query}' 相关的结果")
        return ToolResult(output="\n\n".join(results[:8]))


def _strip_tags(text: str) -> str:
    """剥离 HTML 标签并清理空白。"""
    text = re.sub(r"<[^>]+>", "", text)
    return _html.unescape(text).strip()


WEB_SEARCH_TOOL = ToolDef(
    name="web_search",
    description=(
        "联网搜索（统一入口，需要检索任何外部信息时优先用本工具）。"
        "后端按序自动降级：Searchpin（首选 —— 多引擎检索 + 嵌入重排，"
        "结果质量最高）→ DeepSeek 官方搜索（备用）→ 免费兜底。"
        "返回按相关度排序的标题、链接与摘要。"
        "需要读取某条结果的完整正文时，再用 mcp__Searchpin__web_fetch。"
    ),
    parameters_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "搜索词。支持站内限定与时效约束（site: / -site: / "
                    "after: / before: / lang:），可组合使用。"
                ),
            },
            "max_results": {
                "type": "integer",
                "description": "返回条数上限（1-50，默认 8）。",
            },
        },
        "required": ["query"],
    },
    handler=web_search_handler,
    is_kernel=True,
)
