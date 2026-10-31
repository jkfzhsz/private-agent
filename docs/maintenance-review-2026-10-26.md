# PA 阶段性维护检查与优化升级方案（2026-10-26）

> 检查范围：2026-10-12（F-1 修复）至 10-25 最近活跃会话。取证方式：DB 只读查询 + 日志 + 代码走读 + 外部调研。PA 检查时未运行（8765 无监听），所有结论基于历史数据。

## 结论先行

1. **主体运行健康**：F-1 记忆注入修复已在生产复验通过（stable_memory 最后注入 10-25 10:20）；容量治理生效（活跃 320 顶格上限、归档 1185、字面重复 0）；工具链无悬挂（tool_call/tool_result 78:78 完全匹配）；事件量健康（单轮峰值 525，远低于 5000 告警线）；近 7 天真实错误仅 2 条且均为已知项。
2. **发现 1 个高危缺陷（P1）**：WS 断连补提取**无幂等守卫**——10-25 session 42693（6 轮会话）在 46 分钟内触发 **7 次全量提取**，落库 78 条，同一信息以 fact/preference/decision/todo 四种类型重复写入。字面查重为 0，但语义近重复全部绕过 0.70 合并阈值。
3. **外部趋势与 PA 高度相关**：2026 年记忆系统共识是「extract-consolidate-retrieve 循环 + 分层巩固」（Mem0/MEMTIER），PA 的 P1 问题恰是该共识的核心论点——"决定什么值得成为记忆，如何避免同一事实的 40 个噪声副本"。
4. **建议**：批准 A 组（3 项低风险修复，直击 P1）；B 组（合并算法升级 + type 配额）观察一个周期；C 组纳入 v0.6.0 Mission 层设计参考。

---

## 一、运行自检

### 1.1 健康面（已验证 ✅）

**运行时补充检查（10-26 09:25 PA 启动后）**：启动自检五项全绿——sidecar started（127.0.0.1:8765）、DB schema migrated（幂等）、KB embedding consistency verified、model chains consistent（三链检查 unconfigured=[]）、master key 三源一致（process_env/user_env/backend_env 全 True）；当日 0 ERROR / 0 WARNING；`/health` 返回 ok；前端 WS 已连接；MCP stdio 进程已拉起（mempalace-mcp.exe PID 6716、searchpin-server.exe PID 5764，iFinD 为 HTTP 型无本地进程）。启动后尚无用户轮次，`context_injected` 的运行时确认待首条消息后复验（判据：查新会话的 `payload->>'source'` 分布）。

| 检查项 | 判据 | 结果 |
|---|---|---|
| 长期记忆写入 | 近 7 天写入 88 条，最后写入 10-25 10:49 | ✅ 正常 |
| 长期记忆召回注入 | context_injected 按 source：stable_memory 28 次（最后 10-25 10:20）、per_turn_recall 26、stable_kb_auto 19、stable_lessons 8 | ✅ F-1 修复已复验，A-1 每轮召回运行中 |
| 短期记忆（messages） | 近 30 天 2,439 条，最后 10-25 10:48 | ✅ 正常 |
| 容量治理 | 活跃 320（=上限，顶格控制）、归档 1,185、同 scope 字面重复 0 组 | ✅ 生效 |
| 记忆淘汰 | 近 7 天 10 次 eviction，deactivate_lowest 修复后排序正常 | ✅ 正常 |
| 工具调用 | tool_call 78 = tool_result 78，无悬挂；code_execution、mempalace 写入均在用 | ✅ 正常 |
| MCP 配置 | mempalace + Searchpin + hexin-ifind 系列在册，均 enabled | ✅ 正常 |
| 模型链 | text/fallback = [deepseek-v4-flash, step-5-preview]；vision = [step-5-preview]；deepseek-v4-flash last_test_ok=true（10-18） | ✅ 已演进（step-5-preview 入列） |
| 事件风暴 | 近 7 天单轮峰值 525（10-19），远低于 5,000 告警线 | ✅ StreamCoalescer 治理维持有效 |
| 错误 | 近 7 天 error 事件 2 条：10-24 用户主动停止；10-19 tokenrhythm 403（已知实名问题） | ✅ 无新增异常 |

### 1.2 问题清单

**P1 🔴 WS 断连补提取无幂等守卫 → 重复提取风暴**（根因已代码级定位）

证据链：
- session 42693 共 6 轮，`memory_extracted` 事件 7 次：10:03/10:06/10:09/10:12/10:15/10:49，其中 5 次密集落在 turn 2（09:50~10:15，长轮次 25 分钟）内，间隔 ≈3 分钟（= 180s idle timeout + 重连延迟）。
- 每次 parsed 9~23 条，B-1 merged 仅 1~6 → 78 条落库，单日写入 79 条。
- 内容对照：「注册申请编号以10520开头」双写；「不要修改模板的排版、结构和格式」以 fact/preference/decision/todo 至少 5 个变体落库。
- 代码根因：`main.py:1454` 每次 `WebSocketDisconnect` 都调用 `_session_end_memory_extract`；其守卫（`main.py:432`）只有 `max_turn % interval < 2`（轮次取模），**不看距上次提取的时间/内容增量**。前端长轮次无事件推送期间周期性断连重连（合法行为），每次断连即触发一次全量提取。
- 提取输入无「已提取内容」边界：每次提取都面对几乎相同的会话历史，提取模型每次产出高度相似的新记忆。

**P2 🟡 语义近重复绕过 B-1 合并阈值**：0.70 阈值基于字面相似度，改写措辞即穿透。P1 把这个缺口放大了 78 倍/日。

**P3 🟡 高重要度竞争持续恶化**：imp≥0.9 活跃 213/320（67%），10-12 基线为 121。decision 占 192 条（60%）。B 方案（type 分层配额）触发条件「活跃>350」未到，但按 79 条/日异常速率推算，若 P1 不修，几天内即触顶挤压。

**P4 🟡 todo 类型无生命周期**：近 7 天写入 28 条（imp=0.5），为 10-25 新出现类型。**核实更正（10-26 实施期查证）**：当前活跃 todo 实为 **0 条**（28 条全部已被淘汰），故 A3 的即时容量收益为 0；其价值在长期卫生——待办无完成态标记，未来新增 todo 同样会常驻参与注入竞争。

**P5 ⚪ 长轮次体验**（观察项，不单独立项）：turn 2 执行 25 分钟 + 期间 WS 周期断连重连。断连本身无害（有 replay），但它是 P1 的放大器。

### 1.3 上下文注入合理性评估

按 source 统计近 7 天：status_bar 518 次为最大注入源（每轮注入），其次 per_turn_recall 26、stable_kb_auto 19。结构上 PA 已实现业界推崇的「分层注入 + 按需召回」（渐进披露），**架构方向正确，无需重设计**。可选优化：status_bar 每轮注入的 token 记账（见 C3）。

---

## 二、外部调研摘要

### 2.1 记忆系统（与 P1~P4 直接相关）

| 来源 | 核心观点 | 对 PA 的启示 |
|---|---|---|
| Mem0（2026 报告） | 记忆 = extract-consolidate-retrieve 动态循环，不是被动存储。合并式记忆 6.9k tokens/查询 vs 全量塞窗 26k（**-73% 成本**），LoCoMo 92.5 / LongMemEval 94.4 | P1 的本质就是缺 consolidation 的幂等性；「决定什么值得成为记忆」比「存一切」重要 |
| MEMTIER（2026 预印本） | 只追加情景层 + **异步巩固守护进程**；记忆被跨多个不相关触发反复检索时才晋级语义层；五维加权检索（相关性/时效/结果/频率/结构） | 提取应独立于断连事件、按内容增量调度——正是 A1+A2 的理论依据 |
| 人类启发记忆架构（arXiv 2605.08538） | 六机制：睡眠期巩固、干扰式遗忘、记忆痕成熟、**检索时再巩固**、实体知识图、多线索检索。去重巩固 97.2% 精度、存储 -58% | 「检索时再巩固」（recall 时顺手更新）是低成本的再巩固机制，远期可借鉴 |
| MRAgent | 把检索嵌进推理循环，逐步重建而非一次性相似度匹配，复杂推理 +23% | PA 语义检索（C 档）的候选路线 |

### 2.2 上下文管理

- **Anthropic 共识**：先最大召回再收紧精度（premature compaction 导致目标漂移）；分层压缩顺序 = **先 offload（可恢复）再 summarize（有损）**；摘要必须保留「目标/状态/决策理由/下一步」。
- **锚点模式**：关键决策与状态变更的轮次作为「锚」跨压缩存活——PA 的 checkpoint 事件已是雏形。
- **渐进式摘要**：每 K 轮更新 running summary，避免一次性压缩长对话的质量损失。
- **上下文预算表**（128K 参考分配）：system 3% / 工具定义 2% / RAG 15% / 压缩后历史 25% / 工作记忆 28% / 安全缓冲 22%。
- **工具清单精简**：每次调用都注入全部工具 schema，清单膨胀直接推高成本并诱发选错工具——与 PA「skill_binding=起始工具种子」设计一致，方向已对。

### 2.3 协议生态与行业动态（2026 下半年）

- **MCP 2026-07-28 规范**：无状态核心（任意实例可处理请求）+ Tasks 扩展（长任务返回句柄，断线后任意实例可续）——对 PA v0.6.0 Mission 层长任务编排是直接的设计参考。
- **A2A 1.0**（150+ 组织）：签名 Agent Card、跨信任边界协作；Agent Plugins 1.0（技能 + MCP 服务器同包分发）。
- **模型动态（10 月）**：Claude Opus 5.5（$4/$20 per M tokens，长上下文代理循环成本大降）；Microsoft Decision-1（Qwen3.5-9B 决策专用，中位延迟 35x 低，$0.042/M）；Claude Managed Agents 单次 1,000 并行子代理动态工作流；OpenAI dots 常驻代理；GPT-6.1 Astra 因安全测试未过被取消（自治能力须更强验证）。
- 对 PA 的现实意义：**国内 provider 生态（DeepSeek/Step/GLM）的价格与能力曲线仍在快速下移**，PA 的多 provider + 三链架构是对冲这一变化正确姿势；Decision-1 类小模型预示「路由分级」（决策用小模型、生成用大模型）可作为 v0.6+ 的省钱杠杆。

---

## 三、优化升级方案（风险/收益量化）

| 编号 | 内容 | 风险 | 收益 | 优先级 |
|---|---|---|---|---|
| **A1** | 断连补提取加幂等守卫：距上次成功提取 <30 分钟 或 尾部新增 user 轮次 <2 → 跳过。改动 `main.py:_session_end_memory_extract`（查最近一次 memory_extracted 事件时间） | 低：纯加守卫不动提取管线；最坏情况 = 少提取一次（下次断连/8 轮间隔补上） | 直接消灭 78 条/日的重复写入源头；节省 7 次/会话的提取 LLM 调用成本 | **立即** |
| **A2** | 提取 prompt 注入「已提取边界」：把该会话上次提取产出的记忆条目（截断列表）附进提取 prompt，要求只提取增量 | 低：prompt 改动，每次 +几百 token | 源头减少近重复产出；与 A1 双保险 | **立即** |
| **A3** | todo 类型生命周期：todo 记忆 14 天未 access 自动 deactivate（复用 deactivate_expired 机制加 type 条件） | 低：只影响 todo 类型 | 释放 ~28 条容量；防止待办类低价值记忆常驻 | **立即** |
| **B1** | B-1 合并算法升级：字面相似度 → 「字面 OR 2-gram Jaccard + 数字/专名实体重叠」加权分；用 10-25 的 78 条真实数据做回归校准集 | 中：阈值校准不当会误合并高价值记忆；需回归集验证 | 语义近重复根治；一次性治理存量 78 条 | 观察期后（P1 修复后看残余量再定） |
| **B2** | type 分层配额（原 B 方案）：decision/fact/preference/todo 分配额 + todo 动态降权 | 中：改变注入竞争格局，需 A/B 对照 | imp≥0.9 竞争缓解（213 条竞争 8~10 注入位） | 触发条件：P1 修复后活跃仍 >350 或 decision >85% |
| **C1** | MEMTIER 式分层巩固：高频检索事实晋级语义稳定层 | 中高：架构级改动 | 检索精度与规模效率 | 依赖 B1，v0.6+ |
| **C2** | MCP Tasks 式长任务句柄化：Mission 层设计参考 2026-07-28 规范（任务句柄 + 任意实例续跑） | 中高：与 Mission 层耦合 | 长任务断连恢复、无状态扩展 | v0.6.0 Mission 层设计输入 |
| **C3** | 上下文预算审计工具：按轮统计各注入源 token 占用（status_bar 518 次是最大源），对照业界预算表 | 低：只读分析 | 量化数据支撑后续降频决策 | 可选 |

**收益量化（A 组）**：按 10-25 单日数据，异常写入 79 条/日 → 预计 <15 条/日；提取 LLM 调用 7 次/会话 → 1~2 次/会话；活跃容量压力解除（无需扩容 320→350+）。

## 四、建议

1. **批准 A1+A2+A3**：一次原子提交可完成（三个改动点集中在 `main.py` + `memory/manager.py`），测试基线沿用现有 pytest（需 PA 停机约 20 分钟跑全量）。
2. **B1/B2 观察 1~2 周**：A 组上线后复查「近 7 天写入量 + 近重复残余」，若日写入仍 >30 条或 imp≥0.9 占比继续上升再立项。
3. **C2 纳入 v0.6.0 Mission 层设计文档**的参考文献；C3 可作为顺手项。
4. 存量治理：10-25 的 78 条近重复可在 A 组生效后用一次性脚本清理（并查集方式，遵循 10-11 治理铁律），预计活跃 320 → ~260。

---

*取证脚本：`backend/logs/healthcheck_20261026.sql`（只读，可复跑）*

---

## 五、A 组实施记录（2026-10-26，蒋先生批准后落地）

| 项 | 改动 | 文件 |
|---|---|---|
| **A1** | 断连补提取追加两道幂等守卫：① `max_turn - 上次提取 turn < 2` → 跳过；② 距上次提取 < `memory.extract_cooldown_minutes`（30）→ 跳过。时间差用 SQL `EXTRACT(EPOCH FROM now()-created_at)` 计算，规避时区/naive 差异；查询失败降级为放行。原 `max_turn % interval < 2` 守卫保留（零回归） | `private_agent/main.py` `_session_end_memory_extract` |
| **A2** | 提取 prompt 注入「已提取边界」：新增 `MemoriesRepo.get_session_extracted_contents(session_id, limit=15)`（不过滤 is_active —— 已淘汰条目同样算提取过，避免噪声复活）；`MemoryManager._load_extracted_boundary` 构造文本（15 条 × 每条 80 字，上限 ~1200 字 ≈ 500 token）；`EXTRACT_PROMPT_TEMPLATE` 增加 `{already_extracted}` 段 + 「勿重复输出，只提增量」指令 | `memory/memories_repo.py`、`memory/manager.py` |
| **A3** | todo 生命周期接线：`evict_memories` 增加 todo TTL 周期点（写入路径 `insert_with_merge` 已有，补长期无写入会话的兜底）；配置 `todo_ttl_days: 0 → 14` | `memory/manager.py`、`config/config.yaml` |

**验证**：
- 新增单测 11 项（A1 五场景 5、A2 四场景 4、A3 三场景 3 —— 其中 A1 含冷却期可配置、A2 含 token 截断与 repo 缺失降级、A3 含异常隔离），内存相关测试合计 **134 passed**；repo 真实 DB 集成测试 18 passed；配置/硬编码守护 20 passed。
- **A1 真实路径验证**（`backend/logs/verify_a1_guard.py`，真实 PostgreSQL + 事务回滚零持久化）：6 场景全 PASS —— 生产会话 42693（无新轮次）跳过、首断连放行、同轮次重连跳过、冷却期内跳过、2 新轮次+隔 60 分钟放行、仅 1 新轮次跳过。
- **A2 真实输出验证**：session 42693 边界文本 15 条 / 513 字；无记录会话返回占位说明。
- 运行配置读取验证：`extract_cooldown_minutes=30`、`todo_ttl_days=14` 均生效。

**对 10-25 场景的回放推演**：原 7 次提取 → 新守卫下 2 次（10:03 首次 + 10:39 隔 36 分钟且有 2 个新轮次），写入预计 78 → ~20 条。

**生效方式**：`main.py` / `manager.py` / `memories_repo.py` 均为后端代码 → **须重启 PA**（`start-desktop-silent.bat`）后生效。改动未提交，待蒋先生验收。

### 重启验证记录（10:16:54）

| 判据 | 结果 |
|---|---|
| 新进程 | PID 7956 启动 10:16:54（旧 4892 已退出），8765 LISTENING |
| 代码已加载 | 源码 mtime 10:06~10:07 < 启动 10:16:54；`.pyc` 重编译时间 10:16:54~10:16:55（main / manager / memories_repo 三者）→ 运行进程载入的是新代码 |
| 启动自检 | 五项全绿：sidecar started / DB schema migrated / KB embedding verified / model chains consistent（unconfigured=[]）/ master key 三源一致 |
| 错误 | 重启后 0 ERROR / 0 WARNING |
| 前端 | 已连接（admin 请求正常；`GET /admin/sessions/69669` 404 属新会话按需创建，非缺陷） |

**待行为观察（需真实会话）**：
- A1：一次长轮次会话中途断连重连 → `memory_extracted` 不应重复出现（原为每 ~3 分钟一次）。
- A2：同一会话第二次提取 → `memory_extracted.payload` 的 count 应显著低于首次（边界约束奏效）。
- 复查 SQL（近 7 天提取频次 vs 轮次）：

```sql
SELECT session_id, count(*) AS extractions,
       (SELECT count(DISTINCT turn) FROM react_events r2
         WHERE r2.session_id = r.session_id AND r2.turn IS NOT NULL) AS turns
FROM react_events r
WHERE event_type = 'memory_extracted' AND created_at > now() - interval '7 days'
GROUP BY session_id ORDER BY extractions DESC LIMIT 10;
-- 判据: extractions <= turns 为健康; 单日写入 < 30 条
```


