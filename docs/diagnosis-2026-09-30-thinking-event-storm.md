# 诊断报告：前端空白 + 反复弹出轮次上限（2026-09-30）

**结论（已验证）**：不是崩溃、不是数据丢失、更不是"对话混乱"本身 —— 是**推理增量事件风暴打满前端渲染主线程**。

2026-09-30 14:14:48–14:21:30（本地）的 402 秒内，会话 105（系统监控 / 无涯执行 optim #10）
向数据库与 WebSocket 推送了 **27,905 条事件**（其中 `thinking` 26,723 条），
**均值 69 条/秒、峰值 224 条/秒**。前端对每一条 WS 消息执行一次 `setEvents` + 事件列表重渲染，
主线程被占满 → 界面停止刷新（表现为"一直不显示内容"）。
而 `iteration_limit_reached`（轮次上限提示）是 `persist=False` 的独立事件，且恰好发生在
**循环挂起等待用户确认、事件流停止的窗口**，主线程得以腾出 → 弹窗能正常显示。

三个症状（内容空白 / 轮次上限弹窗 / 感觉对话混乱）由同一个根因解释，无需引入其他假设。

---

## 一、现场证据

### 1.1 事件量级（DB：private_agent，表 react_events）

| 会话 | 模型 | 单轮事件量 | 备注 |
|---|---|---|---|
| 105（系统监控，执行 optim #10） | `deepseek-v4.1-flash-global` | T2: thinking **26,723** + delta 1,117 + tool_call 26 | 402 秒 / 27,905 条 |
| 102（系统监控，已归档） | `deepseek-v4.1-flash-global` | T10: thinking 413 + delta 79 | 同一模式 |
| 47338（主会话 PA） | `deepseek-flash` | 每 turn thinking **恒为 1 条**，delta 28–3,120 | 对照组：非推理模型 |

关键对照：**同一台机器、同一天，主会话（非推理模型）每轮只产生 1 条 thinking；
系统监控会话（推理模型）产生 2.6 万条。** 差异变量是模型是否流式返回 `reasoning_content`。

### 1.2 速率（session 105 / turn 2，10 秒分桶）

```
14:17:30   1933 msg/10s
14:17:50   2238 msg/10s   ← 峰值 224 条/秒
14:18:40    559 msg/10s
14:20:10   1252 msg/10s
14:21:00    219 msg/10s
```

对照历史：09-30 的 10:00 / 11:00 / 13:00 时段，`thinking` 分别为 4 / 6 / 1 条**每小时**。
09-29 全天峰值 106 条/小时。**今天下午的峰值高于历史基线约 4 个数量级。**

### 1.3 数据库侧旁证

- `react_events` 12 小时内 `thinking` 34,178 条 / `delta` 18,620 条 —— 全部为今天下午这批。
- `iteration_limit_reached` 在 DB 中**查无此类型** → 反证它是 `persist=False`（仅 WS 推送），
  即**用户看到的弹窗必然来自实时 WS**，说明 WS 通道与前端的 JS 主循环是活的，卡的是渲染。

### 1.4 当日唯一 ERROR（次要缺陷，需一并修）

```
2026-09-30T03:09:49Z (本地 11:09)  user_message handling failed
  react_loop.py:1583  await self._emit_event("tool_result", payload={... "output": tool_result.output ...})
  storage/react_events.py:76  INSERT INTO react_events ... $4::jsonb
  asyncpg.exceptions.UntranslatableCharacterError: \u0000 不能被转换为文本
```

工具输出含 NUL 字符 `\u0000` → Postgres 拒绝 → `_emit_event` 无任何防护 → 异常冒泡到
`run_turn` → **整轮直接失败**（前端表现为本轮内容全丢）。这是 NUL 未清洗 + 事件落库无降级
两个缺陷叠加，与本次事件风暴是**两个独立问题**。

---

## 二、根因链

1. **模型侧**：会话使用推理模型 `deepseek-v4.1-flash-global`，流式返回逐 token 的 `reasoning_content`
   （本次任务为 optim #10：新建 189 行工具 + 改 4 个文件 + 多轮验证，推理过程极长）。
2. **后端侧**：`react_loop.py:786-794` 的 `_emit_reasoning()` 对**每一个推理增量 chunk**
   调用 `_emit_event("thinking", persist=True)` —— 一条 DB INSERT + 一条 WS JSON 推送。
   `_emit_delta()`（`:1901-1907`）同理。**事件数 = token 数**，没有任何合并或节流。
3. **传输侧**：402 秒 27,905 条 → 峰值 224 条/秒的 WS 消息流。
4. **前端侧**：`App.tsx` 的 WS `onmessage` 对每条 `react_event` 直接 `setEvents(...)`，
   触发整棵事件列表（TurnCard 数组）重渲染。224 次/秒 × 每次 20–50ms 的渲染成本
   → 主线程 100% 饱和 → **界面不再刷新**（`confidence: 推断`，基于速率与渲染成本的量级估算；
   直接证据是同一时间窗内 `persist=False` 的轻量弹窗仍可显示）。
5. **轮次上限**：`config.yaml` 的 `limits.max_turns: 8`。T2 内 26 次 tool_call 跨 8 次以上迭代
   → `_ask_continue_or_stop()` 触发（`react_loop.py:1847`），`persist=False` 推送
   `iteration_limit_reached` → 循环挂起等用户（默认 30s 超时自动继续）。挂起期间事件流停止
   → 前端腾出主线程 → **弹窗可见**；用户点"继续"后风暴恢复 → 内容再次不可见。如此循环。

---

## 三、为什么以前没有暴露

- `max_turns` 已从 20 收紧到 8（"防循环爆炸"）→ 同一任务触发上限确认的频次上升，
  把"事件风暴"与"弹窗"两个现象叠加在同一时间窗内，症状才显性化。
- 09-29 及之前，系统监控会话的 `thinking` 量级只有 70–106 条/小时（模型/任务长度不同），
  未越过前端渲染的饱和阈值。
- 今日 optim #10 是一个**长推理 + 多工具 + 多迭代**的复合任务，是首次把三者叠加。

---

## 四、修复方案

### 方案 A（推荐，治本，中等改动）

| # | 改动 | 位置 | 预期效果 |
|---|---|---|---|
| A-1 | `_emit_reasoning` / `_emit_delta` 改为**缓冲 + 定时/定量 flush**（如 200ms 或累积 ≥80 字符合并为一条事件） | `react_loop.py:786-794`、`:1901-1907` | 事件数由 O(token) 降至 O(时间)，26723 → 约 2 千条（**-92%**） |
| A-2 | 流式 chunk **不再逐条落库**（`persist=False`）；iteration 结束时用已有的 `reasoning_acc` 落**一条**完整 reasoning | 同上 | DB 写入量降 2 个数量级；与现有 replay 策略一致（`ws_offset.py:25` 已把 thinking/delta 排除在重放之外，逐条落库本就无重放价值） |
| A-3 | 前端 WS 消息入队 + `requestAnimationFrame` 批量 flush（每帧合并所有 pending 事件，只 setState 一次） | `frontend/renderer/App.tsx`（`onmessage` / `handleWsMessage`） | setState 次数压到 ≤60/s，与后端降频形成双保险 |

**风险**：A-2 会让"逐段推理过程"在刷新/重连后不可回放（现状本就被过滤，无行为退化）。
A-1 会让推理过程以"块"而非"字"呈现（视觉可接受）。

### 方案 B（轻量，立即止血，1 处改动）

给监控场景（无涯）的推理模型**禁用实时 reasoning 流式转发** —— 或在 `_emit_reasoning` 里
仅累积不 emit，迭代结束发一条完整 thinking。
**一行级改动，事件量即时降 99%**，代价是前端不再逐字显示推理过程（对无涯的执行过程几乎无影响）。
适合"今天就要能用"的场景。

### 方案 C（治本，工程量大）

前后端协同**背压/降采样**：前端在事件速率超阈值时 WS 回传 `throttle` 信号，后端据此刻度降采样；
会话级事件预算（如单轮 >5000 条自动降级为仅落 final）。收益最大但需协议扩展与联调。

**我的建议**：**B 先落地止血（今天可用）→ A 作为下一轮迭代（治本）**。
C 暂不做，PA 是单人使用，A+B 已覆盖实际量级。

### 附带修复（与本次同批）

| # | 问题 | 修法 |
|---|---|---|
| D-1 | `\u0000` 导致整轮崩溃 | `insert_react_event`（`storage/react_events.py:75-86`）对 `payload_json` 清洗 `\x00`；`_emit_event` 包 try/except，落库失败降级为"仅 WS 推送 + WARNING"，**不再熔断整轮** |
| D-2 | `_VALID_EVENT_TYPES` 不含 `iteration_limit_reached` 等 `persist=False` 类型 | 已靠 `persist=False` 规避，但目前是"隐式约定"；建议在 `_emit_event` 中显式断言 `persist is False or event_type in _VALID_EVENT_TYPES`，避免后续误用 |

---

## 五、验证方法（验证路径 = 真实路径）

1. **后端计量**：复跑一个长推理任务，SQL 统计单轮事件数：
   ```sql
   SELECT turn, event_type, count(*) FROM react_events
   WHERE session_id = <新会话> GROUP BY 1,2 ORDER BY 1,3 DESC;
   ```
   验收：单轮 thinking ≤ 500 条（当前 26,723）。
2. **前端时延**：DevTools Performance 录制，测"首字可见时间"与主线程占用率。
   验收：主线程 idle ≥ 30%，首字 ≤ 2s。
3. **弹窗不误触**：确认 `iteration_limit_reached` 仍能正常显示（`persist=False` 路径未被破坏）。
4. **NUL 回归**：构造含 `\u0000` 的工具输出，确认不再整轮失败（D-1）。
   回归范围：`tests/` 下 react_loop / react_events 相关用例 + 新增 2 条（NUL 清洗、事件数上限）。

---

## 六、信心标签

| 判断 | 状态 |
|---|---|
| 事件风暴的量级与速率（27905 条 / 224 条每秒） | **已验证**（DB 直接统计） |
| 模型差异导致 thinking 逐 token（推理模型 vs 非推理模型） | **已验证**（对照组会话 47338） |
| `iteration_limit_reached` 走 persist=False（故能显示） | **已验证**（代码 `react_loop.py:1862` + DB 无该类型） |
| 前端主线程饱和是"内容不显示"的直接原因 | **推断**（速率与渲染成本量级成立；无前端性能日志） |
| `\u0000` 导致 11:09 整轮失败 | **已验证**（完整堆栈 + 当日唯一 ERROR） |

---

## 七、实施记录（2026-09-30 当日落地，未提交）

> 蒋先生批准：先实施 B（止血），随后执行 A（治本）。代码与测试已落盘，
> **等待提交批准**（按协作约定：批准前不 commit）。

### 7.1 B —— 止血（已完成）

| 改动 | 位置 | 效果 |
|---|---|---|
| `_emit_reasoning` 关停逐 chunk 转发，仅累积 | `core/react_loop.py` | 推理期间 thinking 事件从 O(token) 降为 0 |
| 轮末由 `has_emitted_thinking` 分支发一条完整 thinking（优先用 `reasoning_acc`） | 同上 | 事件数 O(token) → O(1)/turn |

### 7.2 A —— 治本（已完成；A-3 暂缓）

| 项 | 状态 | 说明 |
|---|---|---|
| A-1 合流器 | ✅ 已实施 | 新增 `core/stream_coalesce.py`：按「时间 or 长度」阈值把逐 token 增量合并成块。首个 chunk 立即发出（首字延迟不劣化）；`feed/flush` 协程，尾部由轮末强制收口。thinking 默认 200ms/200 字符，delta 默认 80ms/40 字符（保打字机手感）。配置 `context.stream_coalesce.*`，`enabled=false` 一键回退逐 chunk |
| A-2 流式不逐条落库 | ⚠️ 已修订、未做 | 原方案拟对流式 chunk 走 `persist=False`。评估后**不做**：合流本身已把写入量降 1 个数量级，而块级落库保留 DSH「model-visible means logged」的审计能力，无回放价值不等于无审计价值 |
| A-3 前端 rAF 批量 flush | ⏸ 暂缓 | 量化理由：合流后 thinking 4.75 条/秒、delta 11.1 条/秒（合计上限约 16 条/秒），前端足以稳定渲染；且 rAF 在窗口最小化时会被暂停，反而引入"积压后一次性爆发"的新风险。**触发条件**：若将来单轮事件数再超 5,000，再上前端批量 |
| D-1 NUL 清洗 + 落库降级 | ✅ 已实施 | 新增 `storage/react_events.sanitize_payload_json()`（替换 `\u0000` 转义序列）；`_emit_event` 落库失败降级为"仅 WS 推送 + WARNING"，**不再熔断整轮**；`ValueError`（event_type 不合法）仍上抛，保持"错误零静默" |

### 7.3 量化效果（生产实测形态复算）

以 09-30 事故的真实形态复算（26,723 个推理 chunk / 402 秒）：

| 场景 | 事件数 | 速率 | 内容完整性 |
|---|---|---|---|
| 旧行为（逐 chunk） | 26,723 | 66.5 条/秒 | ✅ |
| **A-1 thinking（200ms/200 字符）** | **1,910** | **4.75 条/秒（-92.9%）** | ✅ 一字不差 |
| A-1 delta（80ms/40 字符） | 4,455（同形态复算） | 11.1 条/秒 | ✅ |

> delta 在**低速率**场景（实测 2.8 chunk/秒，远低于 12.5 的阈值速率）合流后与旧行为等价
> —— 无副作用；仅在正文高吞吐时才开始合并。

### 7.4 测试

| 范围 | 结果 |
|---|---|
| `test_stream_coalesce.py`（合流器 + NUL 清洗，纯桩） | **10 passed** |
| `test_react_loop*.py` + `test_react_events.py` + `test_pause_turn.py` + `test_eval_replay.py` + `test_context_manager.py`（回归） | **148 passed / 0 failed**（159 秒） |
| `test_react_loop_stream_coalesce.py`（**端到端**：真实 `run_turn` → 合流 → 落库） | **4 passed**（15 秒） |

端到端用例断言：3,000 个推理 chunk 合流后 thinking 事件 < 300 条且拼接内容一字不差；
`enabled=false` 时恢复逐 chunk（300 条）—— 可回退路径可验证。

### 7.5 全量回归（2026-09-30，PA 停机窗口）

**2072 passed / 3 failed**（20 分 08 秒）；无 `SAFE_DELETE` 拦截，汇总可信。

**3 个失败与本次改动无关**，全部归属 `c30ae4d`（无涯 optim #10 新增内置工具后未同步测试断言）：

| 失败用例 | 断言 | 实际 |
|---|---|---|
| `test_kernel_downgrade.py::TestBuiltinKernelMarkers::test_three_downgraded_tools` | 非内核集合 = 4 个 | 5 个 |
| `test_kernel_downgrade.py::TestWhitelistUnchanged::test_whitelist_none_returns_all` | `len(all_tools) == 13` | 14 |
| `test_tools_lifecycle.py::TestBuiltinToolLifecycle::test_tool_registry_contains_all_13_builtins` | 13 个名称集合 | 14 |

证据：`register_all_builtins()` 实际产出 **14** 个内置工具，多出的正是 `render_preview`
（`c30ae4d` 注册为**非内核**）；而本次改动只涉及 `config.yaml` / `core/react_loop.py` /
`storage/react_events.py`，**未触及 `tools/`** —— 归属结论为代码级证据，非推测。

**待办**：这 3 处断言需随 optim #10 同步（13 → 14、非内核集合补 `render_preview`），
属 `c30ae4d` 的收尾，待蒋先生确认后修。

### 7.6 待办

- 前端 tsc/vitest 未跑 —— 本次未改前端（A-3 暂缓）。
- 提交需蒋先生批准（建议：B、A/D-1 拆两个原子提交，或合并为一个 `fix(events)` 提交）。

