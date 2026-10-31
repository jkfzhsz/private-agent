# 工具死循环误判诊断（2026-10-27 会话 56160）

> 现象：蒋先生「对华润集团在苏业务板块定位」任务，第 2 轮被强制终止并提示"检测到工具调用死循环"，随后同一句话重发两次才拿到结果。
> 取证：DB（react_events / messages）+ 代码走读 + 真实 handler 实测复现。PA 运行中，未做任何改动。

## 结论先行

**这不是真死循环，是误判。** 三层缺陷叠加：

| # | 层级 | 缺陷 | 证据强度 |
|---|---|---|---|
| **F1** | 代码级 | 循环检测的参数指纹**只取前 200 字符** → 6 次参数完全不同的调用被判 `same_args` → 第 3 次警告即 `force_stop` 强杀 | **已验证**（full_md5 6 个不同 / prefix200_md5 后 5 个完全相同） |
| **F2** | 工具级 | `web_search` 当前 bing 后端**对不同 query 返回同一批结果**；30 天内 37 次调用仅 19 种输出（49% 重复），其中一次返回与 query 完全无关的内容 | **已验证**（真实 handler 实测复现，3 个不同 query → 同一 md5） |
| **F3** | 架构级 | office / data_analysis 场景的 skill.yaml **未绑定任何 MCP 工具**，而 MCP 里正好有 Searchpin（搜索）与企查查（企业工商数据）—— 本次任务的主场工具 | **已验证**（读 skill.yaml；本会话 0 次 MCP 调用） |

fatal 链条：F2 让内置搜索不可用 → 模型被迫用 `code_execution` 手搓 urllib 抓 360/官网 → 官网被腾讯云 EdgeOne WAF 拦截、360 结果页是 JS 垃圾 → 反复换 URL 重试（每次代码都不同）→ F1 把"换参数重试"误判成"同参死循环"→ 强杀。

## 一、时间线（10-27，会话 56160，office/子瞻场景）

| 时间 | 事件 |
|---|---|
| 09:17:25 | 用户：「华润集团 大消费板块，逐个定位直接上级单位和一级子公司」（turn 1） |
| 09:17:30 | `memory_search` → 无结果；`web_search` ×1 → 华润官网+百度百科（泛） |
| 09:17:34 | `web_search` ×2（不同 query）→ **返回与上一次几乎相同的结果** |
| 09:17:46–58 | 转 `code_execution` 抓官网：crc.com.cn → **Tencent Cloud EdgeOne 安全验证**；com.hk/cre.com.hk → HTTP 567 |
| 09:18:35 | turn 1 final（自述：官网被 WAF 拦截、搜索三次不同关键词返回同一批结果） |
| 09:19:41 | 用户：「我说的在苏是指在苏州，请重新收敛数据」（turn 2） |
| 09:19:48 | `web_search`（「华润 苏州 苏果 华润万家 门店 雪花啤酒…」）→ 返回**"如何评价哔哩哔哩(B站)"知乎问答**（完全无关） |
| 09:19:48–09:21:39 | `code_execution` **6 次**抓 360 搜索页（每次代码不同：973/1354/1291/1114/984/909/1155 字符）→ 全部是 360 搜索结果页 HTML 碎片 |
| 09:21:35 | `tool_loop_detected`（iteration 6, `same_args`, code_execution）→ 注入警告 |
| 09:21:39 | `tool_loop_detected`（iteration 7）→ 第二次警告 |
| 09:21:50 | `tool_loop_detected`（iteration 8, **force_stop=true**）→ final「检测到工具调用死循环, 已终止本轮执行」 |
| 09:46:37 / 09:48:25 | 用户**重发同一句话两次** → turn 3 出结论、turn 4 生成台账 xlsx |

## 二、F1：循环检测误判（代码级，本次"被终止"的直接原因）

**代码**：`core/react_loop.py:2621`
```python
args_key = json.dumps(args, sort_keys=True, ensure_ascii=False)[:200]
trace_key = f"{tool_name}:{args_key}"
...
recent = self._tool_call_trace[-self._loop_same_args_threshold:]  # 3
if len(recent) >= 3 and len(set(recent)) == 1:
    return "same_args"
```

**数据证据**（turn 2 的 6 次 code_execution）：

| 时间 | full_md5 | prefix200_md5 | 代码长度 |
|---|---|---|---|
| 09:19:48 | 6f61bc6f | 50876f2d | 973 |
| 09:19:58 | 013e1772 | 08728934 | 1354 |
| 09:20:14 | 7d2a2e7a | 99c27948 | 1291 |
| 09:21:10 | accd979b | **08728934** | 1114 |
| 09:21:22 | 4ee216f3 | **08728934** | 984 |
| 09:21:35 | c1fc8397 | **08728934** | 909 |
| 09:21:39 | a65453b2 | **08728934** | 1155 |

完整参数 7 个互不相同（每轮都换了 URL 与解析正则），但都共享同一段样板前缀（`import urllib.request, ssl, re, urllib.parse, time` + `ctx = ssl.create_default_context()` + `HDR={...}`），**200 字符截断后差异全部落在截断线之外** → 判定为"完全相同参数"。

**代价**：模型只得到 2 次警告（`max_warnings: 2`）就被强杀，且警告文案是"你在用**完全相同的参数**重试"——与事实不符，模型无法据此纠正。

**同类缺陷历史**：0.5.1（08-10）修过 `same_tool` 的类似误判（"批量记忆被判死循环"），当时加的是"参数种类 < 3"条件；**`same_args` 的 200 字符截断是同一个 bug class 的第二个出口，一直没修**。

## 三、F2：bing 搜索后端退化（工具级，问题的根本原因）

**配置现状**：`config.yaml tools.web_search.backend = duckduckgo`，但 `backend/.env` 里有 `PA_WEB_SEARCH_BACKEND=bing`（env 优先）→ 实际跑的是 **bing HTML 解析**，而该实现的 docstring 自己写着"尽力而为，部分网络环境可能被反爬"。

**实测复现**（用生产 handler + 会话里的真实 query，NO_PROXY 环境）：

| query | 输出 md5 | 长度 | 命中内容 |
|---|---|---|---|
| 华润集团 大消费板块 业务单元 一级子公司… | 70603148 | 1028 | 华润官网 + 百度百科 |
| 华润集团 六大业务板块 大消费 综合能源… | 718d76ac | 1032 | 华润官网 + 百度百科（同上） |
| **华润万家 华润苏果 苏果超市 组织关系 江苏 门店 2025** | **70603148** | **1028** | **华润官网 + 百度百科（完全相同）** |

第三个 query 与前两个主题完全不同（问的是万家/苏果组织关系），却返回**逐字节相同**的结果 → 搜索后端未按 query 检索，返回的是站点级固定页面。

**生产历史质量**：近 30 天 `web_search` 调用 37 次，**仅 19 种不同输出（49% 重复率）**；本会话第 4 次调用（query「华润 苏州 苏果 华润万家 门店 雪花啤酒 苏州 怡宝 太平洋咖啡」）返回了"如何评价哔哩哔哩(B站)"的知乎问答 —— 结果串号/错乱。

**模型的判断是准确的**：turn 1 的 final 里写明"通用搜索返回退化（三次不同关键词返回同一批结果）"，这是正确的观察；它随后转手搓抓取是**被迫的降级策略**，不是模型乱来。

## 四、F3：场景未绑 MCP（架构级，放大器）

`backend/skills/office/skill.yaml` 的 `dependencies.tools` 只有 8 个内置工具：

```
calculator / code_execution / datetime / file_read / file_write
/ search_knowledge / memory_search / web_search   (+ http_request, enabled: false)
permissions: allow_network: false
```

`data_analysis` 同样只有 7 个内置工具、0 个 MCP。而 config_runtime 里已配置的 MCP 中包含**本次任务最该用的两个**：
- `mcp__Searchpin__web_search` / `web_fetch`（近 30 天全库用了 53 + 24 次，说明可用）
- 企查查 / iFinD（企业工商工商数据）

本会话 **0 次 MCP 调用**。模型在"退化的 web_search + 被 WAF 拦的手搓抓取"之间反复撞墙，而真正能解题的工具不在清单里。

## 五、顺带确认：昨日 A 组修复已生效 ✅

| 判据 | 10-25（修复前） | 10-27（修复后） |
|---|---|---|
| 提取次数 / 轮数 | 7 次 / 6 轮 | **1 次 / 4 轮** |
| 落库条数 | 78 条 | **11 条**（fact 6 / decision 2 / preference 2 / todo 1） |
| 触发点 | 轮内每 ~3 分钟一次 | 仅会话结束（09:52:46） |

P1 断连提取风暴已闭环，写入量从 78 条/会话降到 11 条/会话。

## 六、修复方案

| 编号 | 内容 | 风险 | 收益 | 建议 |
|---|---|---|---|---|
| **A1** | `_detect_tool_loop` 参数指纹改**完整参数哈希**（`sha1(json.dumps(args, sort_keys=True))`，不截断）；同时**新增结果指纹维度**——参数哈希相同 **且** 上一次 tool_result 也相同才判 `same_args`（真死循环的双重特征） | 低：只影响判定精度；误判减少、漏判几乎不会增加（真同参重试结果也必然相同） | 直接消除本次误杀；对 `code_execution`/`http_request` 这类长参数工具尤其关键 | **立即** |
| **A2** | 警告文案修正：`same_args` 的提示改为「检测到你多次调用同一工具，请确认是否在有效推进；若参数已变化但效果相同，说明**工具本身失效**，请换工具或直接说明数据缺口」——当前文案断言"参数完全相同"，与 P1 场景事实不符 | 低：纯文案 | 让模型能正确纠正（本次模型被误导） | **立即** |
| **A3** | `force_stop` 前增加一次「换工具」机会：第三次检测时不直接终止，而注入一条「必须换用其他工具或直接作答」的强指令，再给 1 次迭代 | 低-中：多 1 次迭代成本 | 避免"整轮白跑"，本次可救回 turn 2 | 建议同批 |
| **B1** | web_search 后端加固：① 结果自检——同一 query 或同一后端连续返回完全相同输出 → 返回 error 而非静默成功；② 后端切换（bocha 需 key；或改为优先调用 Searchpin MCP）；③ 在 office/data_analysis 的 skill.yaml 绑定 Searchpin + 企查查 MCP（需同时评估 `allow_network: false` 语义） | 中：涉及工具权限与外部依赖 | 从根上解决"搜索不可用→手搓→死循环"的链条 | 本周 |
| **C1** | 工具能力画像：给每个工具记录近期成功率/重复率，注入状态栏（"web_search 近 7 天重复率 49%，优先用 MCP 搜索"） | 中 | 长期：让模型按实际可靠性选工具 | 观察期后 |

**我的倾向**：先做 A1+A2（一次原子提交，改动集中在 `react_loop.py` 两处），A3 同批或紧随；B1 单独评估（涉及权限语义，需蒋先生决策是否给 office 场景开 MCP 与网络）。

---

## 七、A1/A2/A3 实施记录（2026-10-27，已落盘未提交）

### 实现要点（均在 `core/react_loop.py`）

| 项 | 改法 |
|---|---|
| **A1** | 新增静态方法 `_trace_key(tool_name, args)` = `name:sha1(完整参数 JSON)`，**去掉 `[:200]` 截断**；新增 `self._recent_results: dict[str, list[str]]` 记录每个指纹最近 3 次的**结果哈希**；`same_args` 判定加结果维度 —— 参数连续 3 次相同**且**最近两次结果无差异才判循环 |
| **A2** | `_loop_note_message` 重写：删掉"完全相同的参数"这一与事实不符的断言，改为按两种情况给可执行动作 —— ①换过参数/写法仍同结果 = 工具或数据源不可用，换工具；②确实要同参数 = 路径已走不通，直接作答并说明缺口 |
| **A3** | 三段式：`warnings < max` → 常规警告；`warnings == max` 且未给过机会 → 新增 `_loop_switch_note()` 强指令（"下一次再触发将直接终止，必须二选一：换工具 / 直接作答"），事件带 `force_switch: true`；再触发才 `force_stop` |
| 配套 | `_record_tool_output(trace_key, output)` 在 Phase C 逐 plan 回填结果指纹；`trace_key` 由 Phase A 算好后随 plan 传递（保证 trace 与回填同键）；`_recent_results` / `_loop_switch_warned` 按轮重置 |

### 验证

**真实数据对照**（`logs/verify_loop_fix.py`，取会话 56160 的 11 次真实 `code_execution` 参数）：

| # | 参数长度 | 旧指纹 md5 | 新指纹 md5 | 完整参数 md5 |
|---|---|---|---|---|
| 1 | 769 | 6db16010 | 699b44d9 | 5462cf79 |
| 5 | 1516 | b783b75e | af0fd59e | 17c07934 |
| 7 | 1236 | **b783b75e** | 9df4b2e7 | ab4cce4e |
| 8 | 1086 | **b783b75e** | 062a3d38 | f1987d09 |
| 9 | 1014 | **b783b75e** | 353846d5 | 243d159c |
| 10 | 1284 | **b783b75e** | 2ec3b4de | 148dcfe4 |

- 旧逻辑：第 **9** 次调用判 `same_args`（误杀）
- 新逻辑：11 个指纹全不同 → **放行**
- 完整参数互异：**11/11 种**

**单测**：`tests/test_react_loop_loop_detection.py` 12 passed（原 7 + 新增 5：前缀截断不误判 / 结果不同放行 / 结果相同仍判 / A2 文案 / A3 最后机会救回）；`tests/test_react_loop.py` + `test_react_loop_tool_error.py` 45 passed。

### 行为变更（需知悉）

`max_warnings` 语义从"警告 N 次后强杀"变为"警告 N 次 + 1 次换工具机会后强杀"。默认 `max_warnings=2` 时，最深路径由「第 4 次循环即终止」变为「第 5 次终止」，多花 1 次迭代换取不白跑整轮。


---

*取证脚本：`backend/logs/healthcheck_20261026.sql`（历史体检）、本次直接 SQL + 真实 handler 实测*
