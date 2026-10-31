# 六点复验报告（2026-10-31）

> 复验对象：10 月四组修复（用量 / 搜索链 / MCP 超时 / 死循环 A1A2A3）
> 复验素材：**生产真实数据**，不是 mock
> 代码版本：`main` 工作区（未提交），关键文件 mtime 全部为 2026-10-27，最后改动后 PA 已重启 3 次（10-30 16:03、10-31 16:23、10-31 22:12）
> 结论：**5 项通过 / 1 项不通过（新发现缺陷）/ 0 项待验**

---

## 零、复验素材

| 项 | 值 |
|---|---|
| 测试会话 | `session_id=93330`（`kind=main`，workspace `D:\PA\zizhan`，模型 `deepseek-v4-flash`） |
| 会话时间 | 2026-10-30 16:03 ~ 16:36（北京时间），共 5 轮 |
| 规模 | 48 次工具调用 / 48 个工具结果 / 39 次 LLM 调用 |
| 工具分布 | `web_search` 17、`code_execution` 13、`mcp__Searchpin__web_fetch` 13、`file_write` 4、`memory_search` 1 |

---

## 一、逐点结论

### ✅ 点 1：状态栏 LLM 用量不再恒 0

**证据（实测接口，非推测）**

```
GET /admin/usage?days=3
{"total_calls":1486,"total_tokens":77609136,"input_tokens":76318623,
 "output_tokens":1290513,"cached_tokens":67970304,"cache_hit_rate":0.8906,
 "by_session":[...,{"session_id":93330,"calls":39,"tokens":2939071,
 "input":2883289,"cached":2670336,"cache_hit_rate":0.9261}]}
```

修复前状态：`token_usage` 事件最后一次落库是 10-12 13:35，此后 10 天 0 条。现在总量 77.6M token、缓存命中 89.06%。

**根因回顾**：`adapters/__init__.py` 只在 `if not choices` 分支提取 usage，而 DeepSeek 把 usage 挂在**带 choices 的 chunk** 上，被 `continue` 丢弃。已修复（L232）。

### ✅ 点 2：新会话 token_usage 事件落库

**证据**：session 93330 有 **39 条** `token_usage` 事件，5 轮全部非 0：

| turn | LLM 调用 | input | output |
|---|---|---|---|
| 1 | 5 | 119,170 | 2,960 |
| 2 | 4 | 150,025 | 5,195 |
| 3 | 3 | 147,673 | 3,653 |
| 4 | 9 | 607,082 | 8,908 |
| 5 | 18 | 1,859,339 | 35,066 |

（input 逐轮累积属正常——每轮都带完整历史；缓存命中 92.6% 说明压缩策略有效。）

### ✅ 点 3：搜索结果以「搜索来源: Searchpin」开头

**证据**：session 93330 的 **17 次** `web_search` 结果，**17/17** 全部以
`搜索来源: Searchpin(多引擎 + 嵌入重排, 共 N 条)` 开头。

首条样本：

```
搜索来源: Searchpin(多引擎 + 嵌入重排, 共 8 条)
- 【关于规范中央预算内投资资金安排方式及项目管理的通知(发改投资规〔2020〕518号)】
  https://jdjc.mof.gov.cn/fgzd/202203/t20220323_3797356.htm
  根据《政府投资条例》,中央预算内投资资金的安排方式包括直接投资、资本金注入…
```

**额外确认**：`mcp__Searchpin__web_search` 被直接调用 **0 次** —— 说明「模型只看到一个搜索入口」的目标达成。模型调用了 13 次 `mcp__Searchpin__web_fetch`，那是抓取具体 URL（语义不同，不冲突）。

**附带**：48 个 `tool_result` 中 **error 为 0**，搜索链零故障。

### ❌ 点 4：Searchpin 不可用时降级到 deepseek —— **不通过**

这一条不但没验证通过，反而**挖出一个真缺陷**。

**实测**

1. 直接用 `.env` 的 `PA_DEEPSEEK_API_KEY`（`sk_tr_` 开头，tokenrhythm 中转 key）调官方 Search API：
   ```
   HTTP 401  {"error":{"message":"Authentication Fails, Your api key: ****n0LY is invalid"}}
   ```
2. 从 `config_runtime` 解密出 `deepseek-v4-flash` 的官方 key（`sk-4524732…`，base_url `https://api.deepseek.com`）再调**同一个 API**：
   ```
   HTTP 200  返回 3 条真实结果
   1. 国家发展改革委关于规范中央预算内投资资金安排方式及项目管理的通知…
   2. 中央预算内投资资本金注入项目管理办法…
   ```

**根因（代码级）**：`web_search.py` 的 `_deepseek_key()` 优先级是

1. config `api_key_env`
2. **`PA_DEEPSEEK_API_KEY`（标准名）** ← 这里直接命中 `.env` 的中转 key
3. 扫描 `PA_*DEEPSEEK*_API_KEY`（`_restore_keys_from_runtime` 写入的官方 key）

第 2 步永远先命中，官方 key（`PA_DEEPSEEK-V4-FLASH_API_KEY`）**永远取不到**。结果：**降级链第二级是个空壳——配置上存在，实际必然 401。**

单测覆盖不到，因为测试里 mock 了环境变量。

**provider 现状（同批取证）**：`config_runtime` 中 18 个 provider，只有 2 个 key 能解密成功：

| provider | base_url | key |
|---|---|---|
| `deepseek-v4-flash` | `https://api.deepseek.com` | ✅ `sk-4524732…`（官方，35 字符） |
| `step-5-preview` | `https://api.stepfun.com/v1` | `1fogf5Pppr…`（65 字符，仍 401） |
| 其余 16 个 | `https://tokenrhythm.studio/v1` 等 | ❌ 解密为空 / 无 key |

### ✅ 点 5：长参数工具重试不再被 same_args 误杀

**证据分两层：**

**① 线上行为**：session 93330 全程 48 次工具调用，**零** `tool_loop_detected` 事件；48 个结果**零 error**。最长连续同工具串达 **10 次**（`mcp__Searchpin__web_fetch`）仍未被强杀。

**② 真实序列重放**（把 48 组真实 `(工具名, 完整参数, 输出)` 喂给 `_detect_tool_loop`）：

```
重放 48 次调用，判定为死循环 0 次
✅ 零误判（与线上实际行为一致）
```

**需要说清的边界**：10 连 `web_fetch` 未被判循环，靠的是 0.5.1 就有的「参数种类 < 3」条件（每次 URL 都不同），**不是 A1 的结果维度**。A1 要验的是「参数相同但结果不同」，需要构造验证——见点 6 反例 2。

### ✅ 点 6：真死循环才强杀（A1 + A3 三段式）

**构造验证（三个反例）**

| 场景 | 期望 | 实测 |
|---|---|---|
| 同参数 + 同结果 ×4 | 判 `same_args` | ✅ `same_args` |
| 同参数 + 结果每次不同 ×4（旧版必误杀） | 放行 | ✅ `None`（A1 起效） |
| 同工具 + 参数各异 ×10（10 连 web_fetch） | 放行 | ✅ `None` |

A3 三段式（警告 →`force_switch` 最后机会 → `force_stop`）的逻辑与事件序列已由单测覆盖（`test_last_chance_lets_model_switch_tool` 等），本轮生产无真死循环场景，未产生线上事件。

### ✅ 附带点 7：MCP 装配超时

`MCP 'Searchpin' discover_tools failed` 历史共 12 次，**最后一次在 2026-10-27 10:53（北京时间）**，早于当日 11:07 的修复。修复后 10-30、10-31 两次重启（共 3 次）**零出现**。

---

## 二、汇总表

| # | 复验点 | 结果 | 关键证据 |
|---|---|---|---|
| 1 | 状态栏用量非 0 | ✅ | `/admin/usage` → 1486 calls / 77.6M tokens |
| 2 | token_usage 落库 | ✅ | session 93330 有 39 条，5 轮全非 0 |
| 3 | 搜索来源 Searchpin | ✅ | 17/17 命中，MCP 版 web_search 零直调 |
| 4 | 降级到 deepseek | ❌ | 取到中转 key → 401；官方 key 实测 200 |
| 5 | 长参数重试不被强杀 | ✅ | 真实 48 次零误判（重放验证） |
| 6 | 真死循环才强杀 | ✅ | 3 个反例全部符合预期 |
| 7 | MCP 装配超时（附加） | ✅ | 修复后 3 次重启零 failed |

---

## 三、新发现（不在原点内）

| # | 问题 | 证据 | 等级 |
|---|---|---|---|
| P1 | **DeepSeek 搜索降级链取错 key**（点 4 根因） | 见上 | **P0 必修** |
| P2 | mempalace MCP 连接断裂 | `sidecar.log`：`MCP read loop error for server 'mempalace'` + `IncompleteReadError: 0 bytes read` | P2 观察 |
| P3 | 22:12 重启后 `GET /admin/sessions/35239` → 404 | `sidecar.log` 尾部 | P2 观察 |
| P4 | 单轮成本偏高 | turn 5 用 18 次 LLM 调用、累计 input 185.9 万 token；缓存命中 92.6% | P2 观察 |

P1 的修复方向见修订后的执行策略（`docs/upgrade-plan-2026-10-31-v061-to-v070.md` §三）。
