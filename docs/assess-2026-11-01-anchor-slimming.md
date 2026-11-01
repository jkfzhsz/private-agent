# 锚点瘦身评估（第二版 · 记忆系统优先）

> 修订日期：2026-11-01（第二版）
> **本版推翻第一版结论。** 第一版把瘦身动机框定为「给 iFinD 腾名额」、把 mempalace 当可压缩成本项，价值排序错误；且沿用 config 注释里「每个工具 schema 约 2–3k token」的估算，导致收益被高估约 12 倍。本版按蒋先生指示重新排序：**记忆系统是 PA 的自我认知核心，任何时候排在首位。**
> 方法：真实 `ToolSelector` 代码 + 真实 mempalace `tools/list` + 真实中文 query 打分复算 + 真实 schema 体积实测
> 状态：**评估，未改动任何配置、未改动任何代码**

---

## 零、结论先行

1. **第一版方案（把 mempalace 砍到 5 个）应当否决** —— 不是「稳健」，是「高危且近乎无收益」。理由在第二、三节，三条硬证据。
2. **砍掉锚点 = 永久失明，不是「靠评分竞争回来」**。实测：中文提问对 mempalace 45 个英文描述的 token 重叠是 **0/45**，关键词评分恒为 0；使用计数项在生产中**恒为 0**（每轮新建 `ReactLoop`）。退化后的评分函数**等价于按描述长度排序**——放它们去竞争，胜出的会是 `event_list`(760 字符)、`event_wait`(599)、`mine`(520)、`mesh_peers`(494)，而真正要用的 `mempalace_search` 会落选。
3. **token 收益被高估约 12 倍**。45 个 mempalace 工具真实 schema 合计 **30,823 字符 ≈ 9.6k token**；13 个内置工具 8,859 字符。锚点 57 个约 13k token 量级，**不是第一版说的 145k**。
4. **真正的缺口不在「工具太多」，在「没有兜底 + 评分器看不懂中文」**。而现有兜底 `mcp_browse` 只在无涯（monitor）会话可用，子瞻/白圭/清和三个场景窗口**完全没有按需装配通道**。
5. **正确顺序：先装兜底 → 再修评分器 → 最后才谈锚点分层**。前两步未完成前，任何瘦身都是净损失。

---

## 一、按「记忆系统重要性」重排 45 个工具

第一版按**调用次数**排序（30 天只 3 个被用 → 建议只留 5 个）。这个口径错在：把「最近没用」当成「不重要」，而 `kg_query` 这类工具的价值恰恰是「不常用但必须时刻在场」。

按**对记忆系统可用性的重要性**重排：

| 层 | 定位 | 数量 | 工具 |
|---|---|---|---|
| **L0** | **记忆召回主干** — 缺任何一个，自我认知就断一条腿 | **8** | `search`（唯一语义召回）、`get_drawer`（取全文，search 只回片段）、`list_drawers`（按 wing/room/日期结构化列举）、`kg_query`（结构化事实精确查询，`capability_map` 明确要求查持仓/档案优先用它）、`status`（"我记得什么"的自省入口）、`list_wings`、`list_rooms`、`get_taxonomy`（导航三件套） |
| **L1** | **记忆固化** — 只读不能写，等于记忆停滞 | **4** | `add_drawer`、`checkpoint`（整会话一次落盘）、`update_drawer`（纠错）、`kg_add` |
| **L2** | **记忆维护/纠错** — 低频，但**决定记忆能否被修正** | **12** | `kg_invalidate`、`kg_supersede`、`kg_timeline`、`kg_stats`、`check_duplicate`、`delete_drawer`、`delete_by_source`、`sync`、`mine`、`reconnect`、`diary_write`、`diary_read` |
| **L3** | **图导航增强** — 锦上添花 | **9** | `traverse`、`follow_tunnels`、`find_tunnels`、`create_tunnel`、`list_tunnels`、`delete_tunnel`、`list_hallways`、`delete_hallway`、`graph_stats` |
| **L4** | **多智能体协作协议（RFC 003/004）** — PA 有自己的 events 表与子代理机制，这套用不上 | **9** | `mesh_peers`、`event_append`、`event_list`、`event_wait`、`event_ack`、`task_create`、`artifact_put`、`artifact_get`、`patch_submit` |
| **L5** | 规范与杂项 | **3** | `get_aaak_spec`、`hook_settings`、`memories_filed_away` |

**关键判断**：L0 + L1 = **12 个**，是「记忆系统首位性」的硬底线，任何情况下不得退出常驻。L2 的 12 个是**记忆纠错能力**——不要它们，记忆只能单向膨胀、无法失效、无法清理（这正是 10-25 那 78 条近重复记忆清理不掉的结构原因）。

L3/L4/L5 共 21 个，是真正可以移出常驻的部分。

---

## 二、三条硬证据：为什么「移出常驻」等于「永久失明」

### 证据 A · 中文提问对英文工具描述，重叠 0/45

`selector.py:_tokenize` 只做两件事：英文字母小写词 + 中文 2-gram。而 mempalace 45 个工具的描述**全部是英文**（实测：含中文的工具数 = 0）。

实测 4 个真实中文提问：

```
白圭 帮我查一下我持仓的 8 只股票的仓位情况       → 有重叠工具数 0/45
上次我们讨论的工商银行信贷那部分结论是什么        → 有重叠工具数 0/45
把这次复盘存进记忆宫殿                    → 有重叠工具数 0/45
查询知识图谱里我的持仓事实                  → 有重叠工具数 0/45
```

连「查询**知识图谱**里我的持仓事实」这种和 `mem_palace_kg_query` 字面对应的提问，都是 0 重叠。所以 `kw_score` 恒为 0。

### 证据 B · 使用计数项在生产中恒为 0

`ToolSelector` 在 `ReactLoop.__init__` 里创建（`react_loop.py:391`），而 `ReactLoop` 在 `_handle_user_message` 内部**每条用户消息新建一次**（`main.py:2085`）。`record_usage()` 发生在 `_find_tool`（工具执行阶段），而 `select()` 发生在轮次**开始**——打分时 `self._usage` 永远是空 Counter。

代码里 `usage_score = min(1.0, usage / 5.0)` 这一项，**生产中从未生效过**。

### 证据 C · 退化后的评分 = 按描述长度排序

把 A、B 代进去，实际评分函数只剩：

```
score = 0.6 × 0 + 0 + 0.1 × min(1, len(description)/200)
```

实测排序与「描述字符数降序」**前 10 名完全一致**。得分区间 0.017 ~ 0.100，唯一区分因子就是描述长度。

于是若把 mempalace 移出锚点、让它们参与 top-N 竞争，**会被选中的是**：

| 排名 | 工具 | 描述长 | 它实际是干什么的 |
|---|---|---|---|
| 1 | `mempalace_event_list` | 760 | 多智能体协作事件日志 |
| 2 | `mempalace_event_wait` | 599 | 阻塞等待协作事件（最长 5 分钟） |
| 3 | `mempalace_mine` | 520 | 把目录挖掘进宫殿 |
| 4 | `mempalace_mesh_peers` | 494 | 多副本网格节点 |
| 5 | `mempalace_diary_write` | 324 | 写日记 |

**而 `mempalace_search`、`get_drawer`、`kg_query` 全部落选。** 讽刺的是，`event_list` 同时是全场 schema 最贵的工具（2,267 字符）——评分器最偏好的，正是记忆系统最不需要的。

> `builtins/__init__.py` 里已经写着同样的教训：*「非内核工具靠 top-N 竞争，新工具无历史评分被筛掉 → 白圭『工具列表没有 memory_save』」*。同一个失效模式，只是当时用 `is_kernel=True` 修的，不是修评分器。

### 补充事实 · 兜底通道只对无涯开

`react_loop.py` 有 `_apply_assembly`（按需装配 MCP server），入口是 `mcp_browse` 工具。但 `MCP_MANAGER_TOOLS` 只在 `kind == "monitor"` 时装配（`admin.py:312-327`）。

**结论：子瞻、白圭、清和三个场景窗口没有任何「把工具装回来」的通道。** 第一版把 R1 描述为「无按需发现兜底」，实际比这更糟——兜底存在，但只对无涯一个窗口开。

---

## 三、收益重算：token 高估约 12 倍

第一版引用 config 注释「每个工具 schema 约 2–3k token」，推出「58 个 ≈145k token、省 95k」。**这个估算不成立。**

实测（OpenAI tools 格式序列化，`separators=(",",":")`）：

| 对象 | 工具数 | schema 字符 | 估算 token（@3.2 字符/token） |
|---|---|---|---|
| mempalace | 45 | **30,823** | **≈ 9,632** |
| 内置工具（全部） | 13 | 8,859 | ≈ 2,768（中文描述实际更高） |
| 锚点合计 | 57 | — | **≈ 13k 量级** |

mempalace 的 schema 里 60% 是参数定义（18,413 字符）、26% 是描述（8,137 字符）——都不算臃肿，平均每个工具仅 685 字符 ≈ 214 token。**config 注释的「2–3k token/工具」高估了约 10 倍。**

于是真实收益：

| 项 | 第一版声称 | 实测 |
|---|---|---|
| 砍掉 33 个工具（L2–L5）能省 | ≈95k token | **≈ 7k token/轮** |
| 占 128k 上下文窗口 | 74% | **≈ 5.5%** |
| 计入 89–92% 缓存命中后的费用影响 | 未计 | **可忽略** |

**唯一站得住的收益是「注意力集中」（58 → 25 个候选），代价是记忆能力。** 在记忆优先的排序下，这笔交易不划算。

---

## 四、成本重算：损失的是「记忆纠错能力」

第一版把成本写成「改两行配置 + 重启」，那是**执行成本**。真实成本在能力侧：

| 层 | 移出常驻后失去什么 | 严重度 |
|---|---|---|
| L0 | 自我认知直接断腿（召回/列举/图谱查询看不见） | **不可接受** |
| L1 | 记忆只读不能写，会话无法固化 | **不可接受** |
| L2 | **无法 invalidate 过期事实、无法 supersede 变更、无法 sync 清理、无法 update 纠错** —— 记忆只能单向膨胀。这正是 10-25 那 78 条近重复记忆清不掉的结构原因 | **高** |
| L3 | 跨域联想能力下降（tunnel/traverse） | 中 |
| L4 | 无影响（PA 用自己的 events 表） | 无 |
| L5 | 无影响 | 无 |

真正可以安全移出的只有 **L4 + L5 = 12 个**，省下的 token 约 1.5k。**不值得为它冒任何风险。**

---

## 五、按记忆优先的正确顺序

第一版直接跳到「改配置」，跳过了两个前置条件。正确顺序是：

### P0 · 先给兜底（前置条件，未做则一切瘦身是净损失）

两个候选，建议先做 A：

| 方案 | 内容 | 成本 | 粒度 |
|---|---|---|---|
| **A（建议）** | 把 `mcp_browse` 从 monitor 专属下放到全部场景会话 | 改 `admin.py` 装配白名单 + `main.py` 同源处，约 10 行；需重启 | **server 级**（装回 mempalace = 45 个全回） |
| B（治本） | 新增内核工具 `tool_discover(keywords)`：按关键词检索全池，返回匹配工具的 schema | 新工具 + 测试，约半天 | **工具级**（真正按需） |

A 是 server 级，粒度粗但当天可落地；B 才是第一版 R1 所说的「按需发现」。**建议 A 先止血、B 排进 v0.7.0。**

### P1 · 再修评分器的跨语言匹配

不修这个，记忆工具永远只能靠 `always_include` 硬绑，锚点就永远降不下来。最小改动方向：

- `_score()` 增加中文别名维度：从 config 读一张「工具名 → 中文关键词」表，中文 query 命中即加分
- 注意：**`harness.tool_descriptions` 覆盖帮不上忙** —— 它在 `_to_schema()` 阶段生效，而 `select()` 打分读的是 `td.description` 原值，两者时序不同
- 顺带修证据 B：把 `ToolSelector._usage` 提升为会话级（复用同一实例），让 `usage_score` 真正生效

### P2 · 最后才谈锚点分层

只有在 P0 + P1 落地、且验证过「移出的工具能被召回」之后，才可以：

```
L0 + L1（12 个）常驻 → 锚点 = 9 内核 + 12 mempalace + 1 memory_search + 1 Searchpin(web_fetch) = 23
top_n: 25
```

届时 L2–L5 共 33 个退出常驻，省 ≈7k token，且**有兜底可召**。

### P3 · 诚实结论：这件事的优先级应该降低

即使全部做完，收益是 7k token（5.5% 窗口）+ 注意力集中。

而且 iFinD 这条线现在根本不依赖锚点：**7 个 iFinD MCP server 全部 `enabled=False`，MCP 通道不产生任何工具**，您实测能取数是走 SKILL 通道（`code_execution`）。在 server 未启用前，「腾名额给 iFinD」是个伪命题。真要启用 MCP 通道，那时才需要 P0/P1 的兜底与评分修复——顺序仍然是兜底优先，不是先砍记忆。

---

## 六、修正后的建议

### 立即做（低成本、零风险）

1. **把 `config.yaml` 里「每个工具 schema 约 2–3k token」的注释改掉** —— 它高估 10 倍，已经误导过一次评估
2. **诚实化 `top_n`**：现状 15 是死配置（锚点 57 > 15，`max(1, ...)` 兜底为 1）。要么提到真实值，要么加注释说明「锚点已超限，本项当前不生效」，别让下一个读配置的人再次误判
3. **iFinD 这条线要先分清通道**（实测 `config_runtime` → `tools.mcp.servers`，共 10 个 server）：

   | server | enabled | 说明 |
   |---|---|---|
   | `mempalace` | ✅ True | 记忆宫殿 |
   | `Searchpin` | ✅ True | 搜索 |
   | `codegraph` | ✅ True | 代码图谱（未在 `skill_binding` 中，仅按需装配） |
   | `hexin-ifind-ds-*` × 7 | ❌ **False** | 股票/基金/宏观/新闻/债券/全球股/指数 |

   **7 个 iFinD MCP server 全部未启用** —— 也就是说 MCP 通道当前根本不产生工具。您实测能取到数是走 **SKILL 通道**（`backend/skills/ifind-finance-data` → `code_execution` 执行 API）。

   含义：**在 server 未启用的前提下，讨论「锚点腾位给 iFinD」没有意义** —— 就算腾出名额，候选池里也没有 iFinD 工具。要先决定「是否启用 MCP 通道」（启用后 46 个工具进场，反而更需要 P0/P1 的兜底与评分修复），再谈名额。`skill_binding` 里已有的 `hexin-ifind-ds-*` 声明此时是空转。

### 排期做

4. **P0-A**：`mcp_browse` 下放到三场景（止血）
5. **P1**：评分器中文别名 + usage 提升为会话级
6. **P0-B / v0.7.0**：`tool_discover` 内核工具（治本）

### 明确不做

- ❌ **不砍 L0 / L1 任何工具** —— 记忆系统首位性硬底线
- ❌ **不砍 L2** —— 砍掉等于放弃记忆纠错能力
- ❌ **不在 P0/P1 之前改 `always_include`** —— 无兜底状态下任何裁剪都是不可逆的能力损失
- ❌ **不按「最近 30 天调用次数」决定工具去留** —— 低频 ≠ 不重要，`kg_query` 就是反例

---

## 七、P0 / P1 落地记录（2026-11-01）

### P0 · 兜底：`mcp_browse` 下放到场景会话

| 文件 | 改动 |
|---|---|
| `private_agent/main.py` | 新增 `_ensure_scene_fallback_tools()`（幂等）；场景会话装配处调用（`else` 分支，frozen_tools 之后） |
| `config/config.yaml` | `always_include` 增 `"mcp_browse"`（否则它在 33 个竞争席位上排不到，等于没给） |
| `private_agent/api/admin.py` | `tools-assembly` 视图补 `fallback_tools` 字段，视图不再与事实不符 |
| `tests/test_scene_fallback_tools.py` | 新增 5 个用例（追加/幂等/空池/不改入参/不泄漏写操作工具） |

**只下放 `mcp_browse`，不放开 `mcp_server_add`** —— 后者是改配置的写操作。
`mcp_browse` 三条能力恰好覆盖兜底需求：`list`（发现工具索引）、`exec`（零上下文直接调用）、`assemble/remove`（装回/移除，走既有权限确认）。

### P1 · 评分器：跨语言别名 + 会话级使用计数

| 文件 | 改动 |
|---|---|
| `private_agent/tools/selector.py` | 新增 `keyword_aliases` 解析与 `_alias_score()`；`_usage` 提升为会话级（`_SESSION_USAGE` 有界 LRU 256）；新增 `clear_session_usage()`；`_score()` 增别名维度（取 max，不替代原 token 通道） |
| `private_agent/core/react_loop.py` | `ToolSelector(cfg, session_id=session_id)` |
| `config/config.yaml` | 新增 `keyword_aliases`（33 条：记忆族 1 + L0/L1/L2/L3 共 25 + Searchpin/iFinD/codegraph 3 + 内置 4） |
| `tests/test_tool_selector.py` | 新增 7 个用例（族提升/精确优于族/英文通道不回归/空配置无操作/会话共享/会话隔离/无 session_id 退回实例级） |

**别名词表设计的两级权重**：精确点名 `1.0`、整族通配 `0.6`。原因：整族通配若与精确同权，45 个工具齐平，排序又退回「按描述长度」——正是要修的那个缺陷。

### 实测效果（真实 45 个 mempalace 工具 + 真实 config + 真实中文提问）

模拟 P2 目标态（L0/L1 共 12 个常驻，L2–L5 共 33 个靠竞争，`top_n=25`）：

| 场景 | 竞争席位召回 |
|---|---|
| 修复前（无别名） | **3/8** |
| 修复后（有别名） | **8/8**，且 8 个全部命中竞争席位**第 1 位** |

覆盖的提问类型：事实失效、删除抽屉、同步清理、写日记、找隧道、事实变更替换、时间线、图遍历。

锚点数量：**57 → 58**（`mcp_browse` 进锚点）。`top_n: 15` 仍是死配置（58 > 15），属 P2 范围，本次**刻意不动**——先有兜底再谈收窄。

### 仍未闭环

- **需重启 PA 才生效**（配置 + 代码双改动）。
- 别名表是**粗粒度策展桥**，不是语义匹配器：换一种说法仍可能命中不到。真正的安全网是 P0 的 `mcp_browse`，别名只是把高频说法提前抬上来。
- 全量回归未跑（需 PA 停机约 19 分钟）。本次已跑工具层 92 项 + 消息处理 16 项，均通过。

---

## 附 · 复现命令

```bash
cd "D:/Private agent/backend"
export NO_PROXY=* && unset PYTHONPATH

# 45 个工具语义清单
./.venv/Scripts/python.exe logs/list_mempalace_tools.py

# 中文 query 重叠 + 评分退化验证
./.venv/Scripts/python.exe logs/prove_scoring.py

# mempalace schema 真实体积
./.venv/Scripts/python.exe logs/measure_schema_size.py

# 内置工具 schema 体积
./.venv/Scripts/python.exe logs/measure_builtin_size.py

# P0/P1 落地后：锚点数核算
./.venv/Scripts/python.exe logs/sim_anchor_count.py

# P0/P1 落地后：别名表真实召回效果（修复前 vs 修复后）
./.venv/Scripts/python.exe logs/verify_p1_alias.py
```

（脚本均在 `backend/logs/`，已 gitignore）

---

## 修订记录

| 版本 | 日期 | 关键变化 |
|---|---|---|
| 第一版 | 2026-11-01 | 动机=给 iFinD 腾位；建议砍 mempalace 到 5 个；收益按 2–3k token/工具估算 |
| **第二版** | **2026-11-01** | **动机改为记忆系统首位性；结论反转为「L0+L1 不可动、L2 不可砍」；补三条硬证据；token 收益下修 12 倍；新增「先兜底后分层」的顺序约束** |
| 落地 | 2026-11-01 | 蒋先生批准「P0 先装兜底，P1 再修评分器」并实施完毕（见第七节）；待重启 PA 验证；P2 分层未动 |
