# 诊断：搜索工具选择失控 + LLM 用量恒为 0

> 日期：2026-10-27
> 触发：蒋先生报告「希望首先使用 Searchpin，DeepSeek 内置搜索作第二顺位」+「任务状态里 LLM 用量都是 0」
> 关联：`diagnosis-2026-10-27-tool-loop-false-positive.md`（本次死循环的另一个维度）

---

## 一、结论先行

| # | 现象 | 根因 | 定性 |
|---|---|---|---|
| 1 | LLM 用量全 0（10-12 起 10 天零记录） | `adapters/__init__.py` 流式 usage 只在 `choices` 为空的分支提取，而 DeepSeek 官方把 usage 挂在**带 choices 的最后一个 chunk** 上 → `ChatResult.usage` 恒 `None` → `BillingRecorder` 守卫跳过 → 无 `token_usage` 事件 | 代码缺陷，已修 |
| 2 | 模型不用 Searchpin，反复调 builtin `web_search` | 两个同义搜索工具并存（`web_search` / `mcp__Searchpin__web_search`），**无优先级约束**，模型偏向短名;而 builtin 的 `bing` 后端已退化 → 返回串号结果 → 模型重试 → 触发死循环 | 设计缺陷，已修 |
| 3 | Searchpin 偶发装配失败 | `_load_server_tools` 的 `discover_tools` 超时硬编码 **10s**，而 office 场景 9 server 并发装配首轮实测 **9.8s**（Searchpin 内含 embedding 重排模型，冷启动慢）→ 余量 0.2s | 参数缺陷，已修 |
| 4 | Searchpin 结果质量不稳（摘要空/跑题） | 走 baidu/bing_cn 引擎时 `snippet` 常为空，仅 title+url；无摘要结果对模型是负价值 → 诱导反复重搜 | 质量门缺失，已修 |

---

## 二、证据链

### 2.1 LLM 用量为 0

```
前端读 /admin/usage
  ← 聚合 react_events 的 token_usage 事件
  ← BillingRecorder.record_usage（守卫 result.usage is not None）
  ← ChatResult.usage
  ← chat_stream 的 usage 提取        ← 断点在这里
```

- `token_usage` 事件最后一次落库 **10-12 13:35**（session 86451，走 tokenrhythm 中转），此后 10 天 0 条。
- `system_metrics` 的 session 类 token 指标 166 条全 0。
- provider 直连实测：`api.deepseek.com` 流式**确实返回 usage**，8 个 chunk 里第 7 个 `has_choices=True / choices_len=1 / has_usage=True`。
- PA 真实路径实测（`registry.get_adapter` + `chat_stream`）：

```
[deepseek-v4-flash] chat_stream → usage=None   used_provider='deepseek-v4-flash'
[deepseek-v4-flash] chat        → usage=TokenUsage(32/8/40)   ← 非流式正常
```

**根因**：原代码

```python
choices = chunk.get("choices") or []
if not choices:
    if chunk.get("usage"):          # ← 只在"无 choices"分支提取
        usage = self._extract_usage(chunk["usage"])
    continue
```

10-12 之前走 tokenrhythm 中转（遵守 OpenAI 标准的独立 usage chunk），所以正常；切到 DeepSeek 官方后 usage 与 choices 共存于同一 chunk，被整段 `continue` 丢弃。

### 2.2 搜索工具选择失控

近 30 天工具调用分布：

| 会话 | 日期 | 搜索工具 | 次数 |
|---|---|---|---|
| 4565 | 10-19 | Searchpin | 10 |
| 42693 | 10-25 | Searchpin | 2 |
| **56160** | **10-27** | **builtin `web_search`** | **4（0 次 Searchpin）** |

三个会话都是 `office` skill（`skill_binding.office = ["hexin-ifind-ds-*", "mempalace", "Searchpin"]`），且 `tool_selection.always_include` 已含 `mcp__Searchpin__*` —— **Searchpin 必然注入模型可见集**。

所以不是"装配不上"，而是"有得选但不选"。选择结果在同一会话内甚至不一致。

后果被放大：builtin 当时锁在 `bing` 后端（`.env` 的 `PA_WEB_SEARCH_BACKEND=bing` 覆盖 config），bing HTML 解析已退化 —— 实测 3 个不同 query 返回**逐字节相同**结果（md5 `70603148`），近 30 天 37 次调用仅 19 种输出（49% 重复）。模型拿到无关结果 → 换措辞重搜 → 参数指纹前缀相同 → 被判 `same_args` → `force_stop`。

### 2.3 MCP 装配超时余量

```
office skill_binding = ['hexin-ifind-ds-*', 'mempalace', 'Searchpin']
第 1 轮装配: 总耗时 9.8s  工具数=83   ← 冷缓存, 逼近 10s 硬上限
第 2 轮装配: 总耗时 0.6s  工具数=83   ← 缓存命中
第 3 轮装配: 总耗时 0.2s  工具数=83
```

单 server 实测：`connect 0.02s` / `discover_tools 6.75s`（Searchpin 内含 embedding 重排模型）。

### 2.4 Searchpin 结果质量

同一 query `苏州 追觅科技 扫地机器人 市场份额`：

| 轮次 | 结果 |
|---|---|
| 修复前（原始 JSON） | 第 1 条 snippet 空、URL 是追觅官网关于页；第 2/3 条是**苏州旅游景点**（"苏州"被当主话题） |
| 修复后（格式化 + max_results=8） | 第 2 条精准命中「追觅 2024H1 中国清洁电器线上零售额份额 18%，行业第一，GfK 中怡康数据」 |

对比 DeepSeek 同 query：返回江苏网「苏果三十周年」报道，summary 600-800 字、`authority=3`。

**结论**：Searchpin 覆盖面广但摘要质量不稳定；DeepSeek 摘要质量高（专为模型阅读设计）但来源单一。两者互补，适合做成有序链。

---

## 三、修复

### R1 · 流式 usage 提取（`models/adapters/__init__.py`）

把 usage 检查**提到 `choices` 判空之前**，两种上游形态都能命中：

```python
chunk_usage = chunk.get("usage")
if chunk_usage:
    usage = self._extract_usage(chunk_usage)
choices = chunk.get("choices") or []
if not choices:
    continue
```

### R2 · 搜索后端链（`tools/builtins/web_search.py`）

单后端 → **有序降级链**，首个质量达标的结果胜出：

```
searchpin（首选）→ deepseek（第二顺位）→ duckduckgo（兜底）
```

- `_pick_backends()`：支持 `PA_WEB_SEARCH_BACKENDS`（逗号链）/ `PA_WEB_SEARCH_BACKEND`（旧单值）/ config `backends` / config `backend` / `duckduckgo`
- `_search_deepseek()`：`POST https://api.deepseek.com/v1/tools/search`，key 自动探测（`PA_DEEPSEEK_API_KEY` → `PA_*DEEPSEEK*_API_KEY`）
- `_search_searchpin()`：复用 Searchpin MCP 的 `web_search`，把 JSON 格式化成人读文本
- **质量门**：Searchpin 返回结果但**摘要全空** → 视为不可用，继续降级（防"无摘要结果诱导重搜"）
- `WEB_SEARCH_TOOL` 描述改为「联网搜索统一入口」+ `is_kernel=True`（始终可见）
- `max_results` 参数化（1-50）

消除歧义的关键：**模型只需调一个 `web_search`，链内部自动走 Searchpin** —— 不再依赖模型在两个同义工具间做概率选择。

### R3 · MCP 发现超时（`tools/mcp_tools.py`）

```python
_DISCOVER_TIMEOUT_DEFAULT = 25.0
_DISCOVER_TIMEOUT_MIN = 15.0
_DISCOVER_TIMEOUT_MAX = 30.0

def _discover_timeout(self, svc):   # 从 server 的 timeout_sec 派生并 clamp
    ...
mcp_tools = await asyncio.wait_for(
    client.discover_tools(), timeout=self._discover_timeout(svc)
)
```

下限 15s 给冷启动留余量；上限 30s 防单 server 拖死整个 gather。

### R4 · 配置（`config/config.yaml` + `backend/.env`）

```yaml
web_search:
  backends: ["searchpin", "deepseek", "duckduckgo"]
  backend: "duckduckgo"        # 旧单值, 仅 backends 缺省时生效
  deepseek:
    base_url: "https://api.deepseek.com"
    api_key_env: ""            # 空 = 自动探测
    count: 8
    need_content: false
```

`.env` 的 `PA_WEB_SEARCH_BACKEND=bing` 已注释 —— 否则 env 单值优先级高于 config 链，链永远不生效。

---

## 四、验证

| 项 | 方法 | 结果 |
|---|---|---|
| usage 提取 | `pytest tests/test_model_adapters.py` | 11 passed |
| usage 真实路径 | `logs/diag_usage_path.py` | `chat_stream → TokenUsage(32/8/40)` ✅ |
| 后端链 + 质量门 | `pytest tests/test_builtins_web_search.py` | 16 passed |
| MCP 超时派生 | `pytest tests/test_mcp_discover_timeout.py` | 8 passed |
| 搜索真实路径 | `logs/verify_web_search_chain.py` | 3 个 query md5 全不同（无串号）✅ |
| 回归 | tool_registry / tool_selector / mcp_tools / main_tools_filter / status_bar / loop_detection / no_hardcoded_models | 47 + 30 + 11 passed |

---

## 五、待办 / 遗留

1. **需重启 PA 生效**（后端代码改动）。重启后观察：
   - `/admin/usage` 是否出现非 0 的 token 计数
   - 新会话的 `react_events` 是否出现 `token_usage` 事件
   - 搜索调用是否走 Searchpin（`tool_call` payload 里 `web_search` 的结果文本应以「搜索来源: Searchpin」开头）
2. **工具死循环修复 A1/A2/A3 未实施** —— 见 `diagnosis-2026-10-27-tool-loop-false-positive.md`。本次搜索链修复消除了 F2/F3 两个放大器，但 F1（参数指纹 `[:200]` 截断）仍在。
3. **DeepSeek Search 计费**：5 元/千次成功请求（失败/空结果不计费）。当前仅作第二顺位，调用量取决于 Searchpin 质量门通过率。
4. **Searchpin 中文垂直查询质量**：baidu/bing_cn 引擎对长 query 易被地点词带偏。可考虑在 `web_search` 描述里提示模型把地点词与主题词分离，或给 Searchpin 传 `topic=news`。
