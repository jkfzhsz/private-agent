# PA 升级方案：0.6.0 → 0.6.1 → 0.6.2 → 0.7.0

> 制定日期：2026-10-31
> 依据：git 实测盘点 + 10 月四组修复诊断文档 + `ref-super-agent-design-2026-10-31.md` 精读笔记
> 状态：**待批准**。本文只做方案，不执行 commit / push / 打包。

---

## 零、结论先行

1. **当前最大风险不是功能缺口，是版本库落后磁盘一个月。** 09-30 之后零提交，10 月的记忆召回升级、事件合并、产物打开、搜索链、用量修复、死循环修复全部只存在于工作区。一次误操作或磁盘故障就是整月返工。
2. **所以升级必须分三层，且严格串行**：先落地（0.6.1）→ 再补短（0.6.2）→ 最后动架构（0.7.0）。跳过落地直接做 Router 化，等于在未保存的文件上做重构。
3. **0.7.0 只提两条架构升级，不做拓宽**：无涯降级为纯 Router、MemPalace 链式召回。两者都能直接回答「为什么主会话会整轮白跑 / 记忆明明写了却召回不到」这两个已复现的问题。
4. **2026-10-31 已用生产数据完成复验：6 点中 5 点通过、1 点不通过。** 不通过的是降级链——它骗过了单测，但骗不过真实 key。根因已定位到代码行，是本次升级唯一 P0 阻塞点。

---

## 一、现状盘点（实测，非推测）

| 项 | 实测值 | 含义 |
|---|---|---|
| 最后提交 | `c30ae4d` 2026-09-30 `feat(office): render_preview` | 之后 **0 次提交** |
| 工作区 | 28 modified + 14 untracked，`+3108 / −179` | 10 月全部成果仅存磁盘 |
| 改动时间跨度 | 09-30 14:45 → 10-27 | 横跨 5 个工作日批次 |
| 定向测试 | **48 passed / 46.03s**（`test_builtins_web_search` `test_mcp_discover_timeout` `test_react_loop_loop_detection` `test_model_adapters`） | 四组修复单测绿 |
| 全量回归 | 基线 1830 passed / ~19 min（需 PA 停机）；**当前未跑** | 真实通过率未知 |
| git tag | 仅 `v0.3.0` | 0.4 ~ 0.6 无 release 锚点 |
| 版本号 | `frontend/package.json` = `0.6.0` | 0.6.0 收尾于 2026-08-28（Mission 层 D 批 4/4） |
| 蓝图 | `private-agent-blueprint.md` 9860 行 / **117 处 `[V2]`** | 未实现项有沉淀处 |
| 分支 | `main`（受保护，禁强推/删除） | 直接提交受保护分支，无 PR 缓冲 |

**未闭环清单（2026-10-31 复验后更新）：**

- ~~四组修复只过单测未过端到端~~ → **已复验：6 点中 5 点通过，点 4 不通过（见 §S0-1）**，证据 `docs/verify-2026-10-31-six-points.md`
- **P1（新，P0）**：DeepSeek 搜索降级链取到中转 key → 第二级永远 401，是空壳
- `step-5-preview` key 仍 401 → `vision_chain` 只有这一个成员，**视觉能力实际不可用**
- B1 权限：`skills/*/skill.yaml` 全为 `allow_network: false` 且 0 个 MCP，待决策
- 10-25 存量 **78 条近重复记忆**待并查集清理
- `deactivate_expired` 阈值 0.3 永不触发（来自 10-11 审计，未复验）
- P2/P3/P4 观察项：mempalace MCP 连接断裂、22:12 重启后 session 404、单轮成本偏高

---

## 二、升级路线总览

```
S0 落地（0.6.1）           S1 补短（0.6.2）        S2 架构（0.7.0）
──────────────────────────────────────────────────────────────────
备份（待执行）              vision key 修复          无涯 Router 化
复验 ✅ 5/6 通过            B1 权限决策             MemPalace 链式召回
修 P1 ⬅ 当前阻塞点          记忆去重
全量回归（需停机）          deactivate 阈值
原子提交 ×9
tag 0.6.1
                              ↓
                       完全阻塞 S2（无基线不测架构）
```

依赖关系：**S0 阻塞一切**；S1-1 与 S1-2 可并行（不同文件、不同权限面）；S2-1 依赖 S1-5（要先有可信回归基线，才能判断 Router 化是否降低了成功率）。

**2026-10-31 复验后的进度修正**：原计划里「等用户手动跑 6 点」已取消——用生产真实数据 + 真实序列重放替代，用户零操作。当前唯一阻塞点是 **P1（DeepSeek key 取错）**，修完即可进全量回归。

---

## 三、S0 落地（0.6.1）：把一个月的工作放进版本库

### S0-0 物理备份（不可逆操作前置，硬性第一）

在碰 git 之前，先把工作区打包到 D 盘：

```bash
# 已跟踪文件的改动
git diff > "D:/Private agent/backup/2026-10-31-wip-tracked.patch"
# 未跟踪新文件
git ls-files -o --exclude-standard > "D:/Private agent/backup/2026-10-31-wip-untracked.txt"
tar -czf "D:/Private agent/backup/2026-10-31-wip-untracked.tar.gz" -T <上面那个清单>
```

**验收**：两个产物都存在且非空；`.env` 已被 gitignore（确认不在清单内）。

### S0-1 端到端复验 —— **已于 2026-10-31 完成，无需你手动跑**

复验用生产真实数据（session 93330，10-30 16:03 的 5 轮搜索任务，48 次工具调用），不再依赖人工观察。完整证据见 `docs/verify-2026-10-31-six-points.md`。

| # | 复验点 | 结果 | 证据 |
|---|---|---|---|
| 1 | 状态栏 LLM 用量非 0 | ✅ | `/admin/usage` → 1486 calls / 77.6M tokens |
| 2 | `token_usage` 落库 | ✅ | session 93330 有 39 条，5 轮全非 0 |
| 3 | 搜索来源 Searchpin | ✅ | 17/17 命中；MCP 版 `web_search` 零直调 |
| 4 | 降级到 deepseek | ❌ | **取到中转 key → 401**（官方 key 实测 200） |
| 5 | 长参数重试不被强杀 | ✅ | 真实 48 次零误判（序列重放） |
| 6 | 真死循环才强杀 | ✅ | 3 个反例全部符合预期 |

**唯一未通过的是点 4，且它是真缺陷不是环境问题** —— 见 S0-1.5。

### S0-1.5 修 P1：DeepSeek 搜索降级链取错 key（P0 阻塞）

**缺陷**：`web_search.py` 的 `_deepseek_key()` 优先级把 `PA_DEEPSEEK_API_KEY`（`.env` 里的 tokenrhythm 中转 key `sk_tr_…`）排在了 `_restore_keys_from_runtime` 写入的官方 key 之前，导致降级链第二级**永远 401，是个空壳**。单测覆盖不到（测试 mock 了环境变量）。

**三种修法，需你选**：

| 方案 | 做法 | 优点 | 缺点 |
|---|---|---|---|
| **A（推荐）** | `_deepseek_key()` 返回**候选列表**，`_search_deepseek` 依次尝试，首个非 401 的胜出 | 自愈；key 顺序再错也能纠正；失败请求不计费 | 多一次 401 往返（仅异常路径） |
| B | `config.yaml` 显式写 `api_key_env: "PA_DEEPSEEK-V4-FLASH_API_KEY"` | 零代码改动，一行配置 | 硬编码 provider 名，改名即失效 |
| C | A + B 都做 | 最稳 | 改动面稍大 |

**验收**：`_search_deepseek()` 端到端返回真实结果（不是 mock）；新增 2 条单测（候选顺序、401 自动换下一个）；不改变 Searchpin 首选地位。

### S0-2 全量回归锚定

PA 停机 → `pytest` 全量（约 19 分钟）→ 记录 `X passed / Y failed`。

- 已知存量失败：Mission 收尾记录里有「存量 6 失败与 Mission 无关」，需核对这 6 条是否仍在。
- 若失败数 > 存量，**停止 S0-3**，先定位。

### S0-3 原子提交拆分（9 个提交，其中 #5 含 P1 修复）

前提：`git add -p` 在非交互环境不可用，跨主题文件用 patch 摘 hunk。

| # | commit message | 主要文件 | 跨主题 |
|---|---|---|---|
| 1 | `feat(memory): 召回升级 + 注入闸门 + 分词 OR 匹配` | `memory/manager.py` `memory/memories_repo.py` `tools/builtins/memory_search.py` + 3 测试 | `context_manager.py` 需摘 hunk |
| 2 | `perf(stream): 事件合并 StreamCoalescer（-92.9% 峰值）` | `core/stream_coalesce.py`(新) `storage/react_events.py` + 2 测试 | `react_loop.py` 摘 hunk |
| 3 | `fix(artifact): 中文名解析 + 主进程导航拦截` | `api/files.py` `frontend/main/{index,preload,window}.ts` `ArtifactPanel.tsx` + 1 测试 | — |
| 4 | `fix(model): 流式 usage 提取前移（DeepSeek 形态）` | `models/adapters/__init__.py` + 测试 | — |
| 5 | `feat(search): 有序链 searchpin→deepseek→duckduckgo + 质量门`<br>body 追加：`+ fix: key 候选列表，避免中转 key 遮蔽官方 key` | `tools/builtins/web_search.py` `config/config.yaml` + 测试 | **含 P1（S0-1.5）改动，同主题合并** |
| 6 | `fix(mcp): 装配超时按 server timeout_sec 派生 [15,30]` | `tools/mcp_tools.py` + 测试(新) | — |
| 7 | `fix(loop): 双维度判据 + 换工具最后机会（A1/A2/A3）` | `core/react_loop.py` + 2 测试 | 与 #2 同文件 |
| 8 | `chore(skills): 场景 system_prompt 工具使用规范` | `skills/{office,data_analysis,frontend_design}/system_prompt.md` | — |
| 9 | `docs: 10 月诊断与方案归档` | `docs/*.md` ×10 | — |

**为什么 #5 合并而不新增第 10 个提交**：P1 修复改的是 `web_search.py` 的 key 选择函数，与有序链是同一主题、同一片代码区域。强行拆成两个提交需要摘取重叠 hunk，风险高于收益。commit body 里列明两段即可。

**跨主题文件清单（风险点）**：`react_loop.py`（#2 事件合并 + #7 死循环）、`context_manager.py`（#1 注入闸门 + 状态栏）、`react_events.py`（#2 + 事件类型）。

**处理顺序建议**：#4 → #6 → #5 → #1 → #3 → #8 → #2 → #7 → #9。理由：无跨主题争议的纯文件先落，越往后越难拆。

**每个提交后立刻跑对应定向测试**，绿了再进下一个；红就停，不要连着提交。

**兜底**：若某个 hunk 拆不干净，宁可把两个主题合进一个提交，在 commit body 里列明「本提交含 A + B 两个主题」——**不要为了拆分而制造半成品提交**。

### S0-4 打 tag + 版本号同步

- `frontend/package.json` `0.6.0` → `0.6.1`
- `git tag -a v0.6.1 -m "..."`（0.4~0.6 缺 tag 的历史不再补，只锚定从现在起）
- **不执行打包**（`build-electron.bat` 由你在普通 CMD 手动跑）

---

## 四、S1 补短（0.6.2）

| # | 项 | 现状证据 | 动作 | 谁决策 |
|---|---|---|---|---|
| S1-1 | 视觉能力不可用 | `vision_chain=[step-5-preview]`，key 401 | 换 key / 换 provider（智谱 GLM-4.6V-Flash 已有免费额度） | **你** |
| S1-2 | 场景无联网能力 | `skills/*/skill.yaml` 0 MCP + `allow_network: false` | A 只给 data_analysis 绑 Searchpin / B 加 office / C 不动 | **你** |
| S1-3 | 78 条近重复记忆 | 10-25 审计 | 并查集聚类脚本 → 人工复核 → 合并 | 我执行，你抽检 |
| S1-4 | `deactivate_expired` 阈值 0.3 永不触发 | 10-11 审计，未复验 | 先复验（查 `importance` 实际分布）再定阈值 | 我给数据你定 |
| S1-5 | 回归基线可信化 | 只在 S0-2 跑过一次 | 把 `X passed / Y failed` 写进 `docs/phase-closeout-0.6.1-*.md` | 我 |

S1 完成后 0.6.2 打 tag。**S1-1 和 S1-2 都是配置类决策，我不擅自改**。

---

## 五、S2 架构（0.7.0，挖深不拓宽）

### S2-1 无涯降级为纯 Router

**依据**（super-agent 精读笔记）：双层架构的核心论断是「Router 掺和执行是长尾的根源」。Super-agent 实验：Router 批处理 batch 1.0→2.8，单次耗时 2.5→3.9s，但**分摊后 6.4→1.6s**；直通 worker 省 37% token（3177 万→2323 万）。

**PA 现状对照**：无涯（主会话）装配了 `code_execution`，而 10 月的两类事故——「整轮白跑」和「死循环误杀」——都发生在主会话自己动手时。

**动作**：把执行类工具从主会话工具集中摘除，强制委派子智能体。

**风险（必须先测）**：无涯对「简单单轮问答」的处理变慢、或 Router 判定错误导致委派给错误的 worker。

**前置门槛**：先跑一周 Router 判定准确率采样，判错率 < 5% 才允许摘工具。

### S2-2 MemPalace 链式召回

**依据**：PA 已有 wing/room/drawer 三层，缺的只是「抽屉内联下一跳 ID + 按需展开」这条边。当前 `memory_search` 分词 OR 匹配已修，但召回仍是单跳。

**动作**：drawer 元数据加 `next_ids` 字段，召回时按需展开一跳。

**风险**：一跳展开可能放大噪音；需要 A-3 多样性阈值（当前 0.40，属校准参数**勿改**）配合。

### S2-3 V2 清单挑选（蓝图 117 处 `[V2]` 中只取 2 项）

- `TagBasedRouter` / `CostAwareRouter`（蓝图 2.9 节）——与 S2-1 同源，Router 化的自然延伸
- 其余 V2 项**一律不动**（挖深不拓宽）

---

## 六、风险登记表

| # | 风险 | 等级 | 触发条件 | 缓解 |
|---|---|---|---|---|
| R1 | 一个月工作丢失 | **高** | 误删除 / 磁盘故障 / safe-delete shim | S0-0 物理备份先行 |
| R2 | 全量回归藏着真失败 | 中高 | S0-2 失败数 > 存量 6 | 停止提交，先定位 |
| R3 | 跨主题 hunk 拆分制造半成品 | 中 | `react_loop.py` / `context_manager.py` 拆不干净 | 每提交后跑定向测试；拆不动就合并并注明 |
| R4 | 端到端复验推翻单测结论 | 中 | **已发生**：点 4 降级链 401，单测全绿也没发现 | 已定位根因，见 S0-1.5 |
| R5 | 提交到受保护 main 分支 | 中 | 无 PR 缓冲 | 只 commit 不 push，等你批；push 前先 `git log` 复核 |
| R6 | safe-delete shim 干扰 | 低 | 跑 pytest 时 | `--basetemp=D:/Private agent/.pytest-tmp`，跑前删；`unset PYTHONPATH` |
| R7 | 其它"配置上存在、实际失效"的空壳 | 中 | 同类 key/权限探测逻辑 | P1 修完后，对 vision_chain / fallback_chain 各做一次真实调用探活 |

---

## 七、明确不做（防止方案膨胀）

- ❌ 不补 0.4~0.6 的历史 tag
- ❌ 不动 `A-3` 多样性 0.40 / `B-1` 合并 0.70 这两个校准值
- ❌ 不重构 `skills/*/skill.yaml` 的权限模型（B1 只做「加绑定」，不改语义）
- ❌ 不碰 Electron 去化 / pywebview（已回滚，止损状态）
- ❌ 不执行任何打包
- ❌ 蓝图 117 处 V2 只取 2 项

---

## 八、需要你批的三件事（2026-10-31 复验后重排）

1. **P1 修法选哪个**（唯一 P0 阻塞点）：A 候选列表依次试（推荐）/ B config 显式指定 `api_key_env` / C 两个都做。
   → 修完降级链才真正成立，才能进全量回归。
2. **全量回归的停机窗口**：PA 必须停（约 19 分钟）。现在跑，还是等你不用 PA 的时段？
3. **S1 的两项配置决策**：视觉 provider（换 key / 换智谱 GLM-4.6V-Flash）、B1 权限（A 只 data_analysis / B +office / C 不动）。

**已无需你决策的**：原第 1 项「S0 是否执行」里的复验环节已被生产数据替代（你零操作），只剩 P1 修复 + 备份 + 回归 + 提交。

S2 现在**只出设计文档，不动代码**，等 S0 完成后单独排期。
