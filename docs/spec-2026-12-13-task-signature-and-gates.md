# 能力沉淀契约：任务签名（TaskSignature）与三条硬门（Gates）

- 状态：**草案，待蒋先生批准**
- 日期：2026-12-13
- 适用范围：`skill_lessons` 的写入侧（沉淀）、合并/去重逻辑、能力寻址规范（capability-ref）。**不含**检索端改造、L1 索引层、强化/衰减/墓碑、路径固化、装配机制改动。
- 上游文档：本文件是 `docs/next-phase-plan-2026-12-13-capability-lifecycle.md` 的 P0 子集（该总纲尚未落盘）。

---

## 0. 要解决的问题

2026-12-13 取证：`skill_lessons` 活跃 **295 条**，其中 `success` 占 **86%**（255 条），抽查内容为任务流水账（"回答……并调用 iFinD 股东数据……"），`search_lessons` 历史调用 **39 次**。

结论：**当前系统在记录日志，不是在沉淀能力。**

日志与能力的分界只有一条：

> 同一类任务下次再遇到，这句话能改变我的做法吗？

本文件把这条分界固化成两个可计算对象：

| 对象 | 回答的问题 | 判定方式 |
|---|---|---|
| **TaskSignature** | 什么算"同一类任务" | 结构化键 + 向量，可存储可比对（§1） |
| **三条硬门** | 什么样的内容才配入库 | 2 条纯代码校验 + 1 条 LLM 受约束输出（§2） |
| **capability-ref** | 经验如何引用一个能力 | 统一命名空间 + 延迟解析（§1.6） |

第三个对象是 2026-12-13 补入的。原因：PA 的能力本身分三条轨（内置工具 / MCP 工具 / 技能），`procedure` 若用裸工具名引用，就无法表达跨轨依赖，且无法应对 MCP server 的动态装配。**没有寻址层，签名与门都建立在不稳定的基础上。**

必须先有 TaskSignature，三条门里的"新颖性门"才有判据；这也是"一致性偏差检测"唯一可行的落点（见 §2.4）。

---

## 1. TaskSignature

### 1.1 结构

```python
@dataclass(frozen=True)
class TaskSignature:
    family: str            # 任务族，受控枚举（§1.2）
    scene: str             # monitor / office / data_analysis / frontend_design / global
    input_kind: str        # 输入模态（§1.3）
    output_kind: str       # 产物类型（§1.3）
    tool_fingerprint: str  # 核心工具集指纹，8 位 hex（§1.4）
    vec: list[float]       # embedding(canonical_text)，1024 维（bge-small-zh 512 + padding，与 kb_chunks 同空间）
    vec_model: str         # 模型标识，如 "BAAI/bge-small-zh-v1.5"，防止模型换版后向量不可比
```

**命名映射（实现时必须遵守）**：签名中的 `scene` 与 DB 列 `scope` 同义——`config` 侧叫 scene（`scene_skills`/`skill_binding`），DB 侧叫 `scope`（`skill_lessons.scope`，含 CHECK 约束）。**不新增 `scene` 列**，避免双名导致联表出错。本文档叙述沿用 `scene`，落到 SQL 一律写 `scope`。

`canonical_text = f"{family} | {output_kind} | {task_summary}"`

设计取舍：
- **不把 `tool_chain` 顺序放进签名**。同一任务换个执行顺序不代表方法不同，把顺序纳入会让签名不稳定。顺序信息属于 `procedure`（"怎么做"），不属于"是什么"。
- **`vec_model` 必须与 `vec` 同时存**。向量一旦跨模型比较即为非法；读到 `vec_model` 不一致的记录，视为"无向量"降级为结构化匹配。

### 1.2 family：受控枚举（硬边界）

**不允许模型自由生成。** 自由文本类别永远无法聚合——这是当前 295 条无聚类的直接原因之一。

**切分判据只有一条：同族任务应共享同一套 procedure 骨架；骨架不同的不该同族。**

不按主题切。按主题切会产出"文档/数据"这类互相重叠、且与"怎么做"无关的类别。

> **2026-12-13 两轮实测（295 条真实经验）：**
> ① 关键词规则按主题切 → 12 类，覆盖 60.3%，且与 LLM 判定**一致率仅 38.6%**，不可用；
> ② LLM 按 procedure 骨架判定 → 首轮 10 族，`other` 仍占 49 条（16.6%），其中学术辅导类成簇 12 条 → **触发 A6 断言** → 补 `academic_coach` 族重判 → **`other` 降至 7 条（2.4%）**。
>
> **占比一律以 LLM 判定为准。** 关键词分类只能作为"是否需要重判"的粗筛，不能作为 `family` 字段来源——两者一致率 38.6% 已经说明问题。

初始 11 族（`other` 另计），新增族需人工批准：

| family | procedure 骨架 | LLM 判定占比 |
|---|---|---|
| `info_collect` | 采集 → 结构化 → 归档 | 23.1%（68） |
| `doc_edit` | 读 → 改 → 校验 → 定稿 | 17.6%（52） |
| `data_derive` | 取数 → 算 → 结论 | 13.6%（40） |
| `academic_coach` | 讲解/辅导 → 结构化输出 | 10.2%（30） |
| `memory_ops` | 写入 → 读回验证 → 建关系 | 9.8%（29） |
| `visual_output` | 设计 → 渲染 → 验证 | 8.1%（24） |
| `env_ops` | 配置/安装/排障 → 验证 | 6.1%（18） |
| `code_debug` | 定位 → 修复 → 验证 | 3.7%（11） |
| `orchestrate` | 委派 → 汇总 | 2.7%（8） |
| `doc_translate` | 读 → 译 → 合并 → 核验 | 2.4%（7） |
| `code_modify` | 改 → 测试 | 0.3%（1） |
| `other` | 兜底 | 2.4%（7） |

与上一版（12 类）的关键差异：
- `doc_generate` + `doc_read` **合并**为 `doc_edit`。理由：两者的落地骨架都是"读→改→校验→定稿"，分家会导致同一套做法被拆进两个族，无法合并。
- `data_query` + `data_analysis` **合并**为 `data_derive`。理由同上，"取数→算→结论"是一条不可切的链。
- `web_research` 放宽为 `info_collect`（不限网络来源）。
- `system_config` 扩为 `env_ops`（含排障）。
- 新增 `orchestrate`（委派汇总）、`memory_ops`（PA 记忆系统操作）、**`academic_coach`**（见下）。
- **删除 `consult_qa`**，理由见下。

#### academic_coach 为什么必须独立成族

- **定义**：讲解或辅导类任务，骨架是"判断用户当前水平 → 澄清概念 / 匹配选题 / 拆解文献 → 结构化输出 → 给出下一步"。
- **体量**：30 条（10.2%），是 `office` 场景的主业务——论文选题匹配、金融估值概念讲解、文献解读、研究设计辅导。
- **首轮被漏**：10 族版本把它全归入 `other`。若沿用，**10% 的经验将无法参与合并与偏差检测**，且它恰是最高频复用的那类。
- **与咨询类的区别**：它有 procedure 骨架（可复用的讲解结构：六段式、四步讲解、分层辨析），而闲聊/陪伴没有。这就是它与 `consult_qa` 的分界。


#### 不入库的明确边界

**咨询 / 陪伴 / 风格类任务不设 family。** 包括闲聊、情绪回应、人格化表达、健康建议话术、"优雅拒绝"这类沟通策略。

判据：**没有可复用的 procedure 骨架**（下次照样靠临场判断，不存在"步骤"）。

此类内容归属：
- 涉及用户偏好的 → `user_memories`（原生记忆）
- 涉及人格与语气 → SOUL 层
- **不进 `skill_lessons`**

门二会自然拒收这类记录，但这条边界必须写明，避免实现时有人"补一个 consult 族"把垃圾请回来。

#### 不复用 task_types 的原因

**不复用 `core/task_types.py::infer_task_type()`**。那是并发限流用的 4 类粗粒度枚举，关键词规则存在明显误判（"报告"→search、"生成"→code），且"翻译"无规则命中会兜底成 search。两者用途不同，不可合并。

### 1.3 input_kind / output_kind

```
input_kind  : text | docx | xlsx | pdf | image | url | code | data | mixed
output_kind : docx | xlsx | pptx | code | report_text | answer | none
```

提取方式：**代码自动推导，不由模型填写**。依据本轮 `react_events` 中 `file_read/file_write/code_execution` 等工具的参数路径扩展名统计；无文件参与则 `text`/`answer`。

理由：模型填这两个字段会引入不确定性，而它们恰恰是签名里最需要确定性的部分。

### 1.4 tool_fingerprint

```python
# 只读侦查类，不构成"方法"
CORE_TOOLS_EXCLUDE = {"web_search", "memory_search", "search_lessons", "system_capabilities"}

def normalize_for_fingerprint(ref: str) -> str:
    """capability-ref → 指纹用归一形式（§1.6）。"""
    if ref.startswith("tool:mcp:"):
        return "tool:mcp:*"      # 抹掉 server 与具体工具名
    return ref                    # tool:builtin:<name> 保持具名

fingerprint = sha1("|".join(sorted({normalize_for_fingerprint(r) for r in core_refs}))).hexdigest()[:8]
```

- 用 `set` + `sorted`，保证顺序无关、确定性。
- 排除只读侦查工具：它们只影响"怎么找"，不影响"怎么做"。
- **MCP 工具在指纹里被归一为 `tool:mcp:*`**：server 改名、增删、换 token 都不应改变"这是什么任务"的判断。具体用了哪个 server 的工具，属于 `procedure` 的精确信息，不属于指纹。
- **指纹是粗筛，不单独判同类**。现实里大量任务的指纹都会是 `code_execution`，区分度有限。它只用来区分"同类任务的两种方法"（§2.4），必须与 `family` + 向量三者联合使用。

### 1.5 生成时机（两个，必须分开）

| 时机 | 产物 | 用途 |
|---|---|---|
| 任务开始（收到用户消息） | `vec_coarse = embed(user_message)` + `scene` | **召回**：宽匹配，宁多勿漏 |
| 任务结束（写入前） | 完整 `TaskSignature` | **合并/去重/偏差检测**：严匹配 |

两者不共用同一个键，这是刻意的：召回要宽（漏召回是致命错误），合并要严（误合并会丢信息）。用一个键同时干两件事，必然有一端妥协。

### 1.6 capability-ref：能力寻址层

#### 1.6.1 问题（2026-12-13 取证）

PA 的能力分三条轨，注册、装配、生命周期都不同：

| 维度 | 内置工具轨 | MCP 工具轨 | 技能 / 经验轨 |
|---|---|---|---|
| 注册结构 | `ToolRegistry._builtins` | `ToolRegistry._mcp_tools`（按 server 分组） | `skill_lessons` 表 |
| 装配决策 | `skill.yaml` 的 `dependencies.tools` | `config.tools.mcp.skill_binding[scene]` | 不参与装配 |
| Frozen hash | 参与 | **不参与**（`main.py`：MCP 属运行时扩展） | 不参与 |
| 命名 | 裸名 `file_write` | `mcp__{server}__{tool}` | 自然语言 |
| 生命周期 | 随代码发版 | 随配置装配，可随时增删/禁用 | 长期积累 |

这不是疏漏，是刻意的分离。**统一管理是错的**：MCP 是配置、经验是数据，若并入同一套生命周期，一次配置变更会波及全部历史经验。

但当前**缺少寻址层**，由此产生四个已定位的冲突：

1. **技能无法声明 MCP 依赖**。`skills/*/skill.yaml` 的 `dependencies.tools` 实测只声明 `file_read`(15) / `code_execution`(15) / `file_write`(14) / `web_search`(2) / `http_request`(2)，**MCP 工具 0 个**。"此技能需要 iFinD"只能写在 config 的 `skill_binding` 里，与技能自身声明不同源，必然漂移。
2. **经验无法表达实现依赖**。`skill_lessons.scope` 仅五值且受 CHECK 约束，没有任何字段能表达"依赖 `hexin-ifind-ds-*`"。server 改名/禁用/换 token 后，经验静默失效，模型不知道自己拿到的是失效方法。
3. **session 装配键混用 scene 与 skill 名**。`main.py` 以 `binding.get(locked_skill_name)` 查绑定，当前能命中仅因 `office`/`data_analysis` 等既是 scene 名又恰好是技能名。一旦激活附加技能（`docx`/`pptx`），`binding.get('docx')` 为 None → `server_ids=None` → **全量装配所有 enabled server**，与"收敛子集"意图相反。
4. **Frozen hash 确定、MCP 实现浮动**。模型看到的内置工具集受 hash 锁定，MCP 可经 `mcp_browse` 的 assemble/remove 中途变化。建立在 MCP 之上的经验，其实现基础不稳定。

#### 1.6.2 命名空间

```
tool:builtin:<name>              # 例：tool:builtin:code_execution
tool:mcp:<server_id>/<tool>      # 例：tool:mcp:hexin-ifind-ds-quote/get_realtime_quote
                                 #     server_id 含横线，用 / 分隔以消除歧义
skill:<skill_name>               # 例：skill:docx
lesson:<id>                      # 例：lesson:317
```

约束：
- `procedure[].tool` **一律存 capability-ref**，不再存裸工具名。
- ref 只做**引用规范化**，不建新表、不改装配逻辑、不引入第四套存储。
- `server_id` 取 `config.tools.mcp.servers[].id` 原文，`*` 通配符**不允许**写入 ref（ref 必须指向确定目标，通配只存在于 `skill_binding` 这类装配声明里）。

#### 1.6.3 两级解析：写入宽松，使用严格

这是本层的关键，直接消除"校验时点 ≠ 使用时点"的缺陷。

| 时点 | 校验强度 | 规则 |
|---|---|---|
| **写入**（门二） | 宽松 | ① 语法合法（前缀在三种之内、字段非空）；② `tool:builtin:*` **必须**存在于全局内置注册表；③ `tool:mcp:*` **允许当前未装配**，记 `resolved=false` 照常入库 |
| **使用**（召回注入 / 模型调用前） | 严格 | 动态解析 ref。解析失败 → 该步骤标注「当前不可用」并返回原因，经验**不整体作废**，只降级该步 |

为什么写入必须宽松：iFinD 的 7 个 server 当前全部 `enabled=False`，不产生工具。若写入时要求"必须已装配"，**金融取数这条主业务线的经验将永远无法沉淀**——整套系统会在蒋先生最核心的场景上失效。

为什么使用必须严格：经验是**声明**，工具是**实现**。声明可以长期存活，实现随时可变。把两者绑死在写入时刻，等价于让历史数据为未来配置背书。

#### 1.6.4 与 Frozen hash 的关系

capability-ref 引入后，**不改变**现有 hash 语义：`_get_frozen_tools` 仍只对内置工具做白名单过滤与锁定，MCP 仍在 hash 之外。ref 是经验侧的解耦手段，不是装配机制的改动。

若未来要把 MCP 纳入 hash，属于独立议题，本文件不覆盖。

---

## 2. 三条硬门

三条门**全部通过**才允许 `EvolutionRepo.add()`。任一不通过 → 按 §2.5 处置。

写入链路改造点：`core/react_loop.py:2495`（`_maybe_reflect` 内 `EvolutionRepo.add` 之前插入 `GatePipeline.check()`）。

### 2.1 门一：反事实门（Counterfactual Gate）

**问题**：删掉这条经验，下次的做法会不同吗？

**判定**：LLM 输出，但被格式硬约束。

必填字段：

```json
"counterfactual": {
  "without": "若无此经验，下次我会 <具体动作X>",
  "correct": "但正确做法是 <具体动作Y>"
}
```

**代码校验（四条，全过）**：

1. `without` 与 `correct` 都非空，且长度 ≥ 12 字符。
2. `similarity(without, correct) < 0.90`。相同即自我重述，无信息量。
3. `without` 或 `correct` 至少命中一个"具体性模式"：
   - **出现工具名裸写**（对照内置工具名单，以及已装配 MCP server 的工具名单）——例：`file_read`、`get_stock_financials`。**2026-12-13 试点修正**：原实现只认能力引用前缀与调用形态，导致 `"只调用 get_stock_financials 取当前PE/PB"` 被判"无具体性"（2/10 误判）；
   - 出现 capability-ref：`tool:builtin:` / `tool:mcp:`；
   - 出现函数/方法调用形态：`[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*\(`；
   - 出现具体数值或阈值：`\d+(\.\d+)?(%|ms|s|维|行|页|条|次)?`；
   - 出现技术指标 / 字段名标识符：`ROE`、`PE`、`status_code` 这类全大写缩写或 `snake_case` 标识符。
4. 二者不得**整句仅由**空泛词构成。空泛词黑名单：
   `注意 / 小心 / 谨慎 / 尽量 / 应该 / 需要 / 建议 / 确保 / 完善 / 优化 / 规范`

   **实现警告（2026-12-13 实测，勿再犯）**：不得实现为"任一句含任一空泛词即否决"。试点中 `[181]` 因含"上一轮**建议**减仓"被判失败、`[109]` 因含"不构成投资**建议**"被判失败——"建议"在业务语境里是名词，不是空话。正确判法是：**只要存在具体性锚点（工具名 / capability-ref / 数值 / 标识符 / 域名 / 调用形态），即视为通过**；空泛判定只用于"完全没有锚点"的情形。

   **域名也算锚点**：`[79]` 的"优先抓取 gov.cn 原文"因域名未被识别而误判，正则需含 `[a-z0-9-]+\.(cn|com|org|gov|net)`。

#### 实现记录（2026-12-15 实测，prompt 必须留"无信息量"出口）

**缺陷**：初版 prompt 只给"输出 without/correct，且必须含具体性锚点（工具名/数值/域名…）"。
结果 LLM 对**闲聊样本**也编出了 counterfactual（`"下次我会直接回复今天天气不错，不调用 get_weather() 也不确认城市"`
/ `api.openweathermap.org` —— 全是编造的工具与域名），门一 **3/3 PASS**，形同虚设。

**修正**：prompt 必须先判断"有没有信息量"，并给明确出口：

- 会不同 → `{"without": "...", "correct": "..."}`（含锚点硬要求）
- **不会不同 → `{"without": "", "correct": ""}`**，并加一句"不要为了填满格式而编造动作或工具名"。

**拒绝码区分**（诊断语义不同，不可混用）：
- `counterfactual_missing`：LLM 明确判定无信息量（空字段）→ **明确拒绝、不重试**（A2 拒绝率的口径）
- `counterfactual_unparsable`：输出无法解析（格式损坏）→ 可重试
- `counterfactual_too_short` / `counterfactual_restate` / `counterfactual_too_vague` / `counterfactual_no_anchor`

**另一坑**：`deepseek-flash` 带 `reasoning_content`，`max_tokens=512` 会被推理耗尽
（`finish_reason=length` → content 空串 → 全部 `unparsable`）。判定类 LLM 调用给 **1500**。

**存量校验**：151/151 条回填 counterfactual 通过四条（此前 146 条；新增 5 条因 `_backfill_apply.py`
的 UPDATE 漏了 `counterfactual` 列为 NULL，已补写并修脚本）。

#### 通过率不能用来衡量门一有效性

2026-12-13 回填的 146 条**全部通过**（100%）。这不代表门一形同虚设——**这 146 条是已通过人工/结构筛选的高质量子集**（"保留-升级"），门一本来就不该误杀它们。

门一的有效性只能在**新写入**的**未筛选**分布上衡量（即 A2：拒绝率 > 30%）。**用存量回填通过率反推门一强度，是统计口径错误。**

**为什么这条必须存在**：当前 86% 的 success 流水账在门一即被拦下——"若无此经验下次会不同吗？"对"我完成了第 4 节翻译"的答案是"不会"，因为下次照样得翻。

### 2.2 门二：可执行门（Executability Gate）

**问题**：能落成"工具 + 参数 + 顺序"或"条件 → 动作"吗？

**判定**：**纯代码校验，不经 LLM**。

必填字段 `procedure`，结构：

```json
"procedure": [
  {"order": 1, "action": "...",
   "tool": "tool:builtin:code_execution",
   "args_hint": "...", "check": "..."}
]
```

`tool` 一律为 **capability-ref**（§1.6.2），不再存裸工具名。

**代码校验（四条，全过）**：

1. `len(procedure) >= 1`。
2. 每一步 `action` 长度 ≥ 8 个字符（拦住"处理数据""完成分析"这类占位）。
3. **至少一步**满足：`tool` 存在且是合法 capability-ref，并按下表分轨校验：

   | ref 形态 | 写入时要求 |
   |---|---|
   | `tool:builtin:<name>` | **必须**存在于全局内置注册表（`_builtins`，与会话装配无关） |
   | `tool:mcp:<server>/<tool>` | 语法 + **已装配校验**：若该 server 当前可连，`<tool>` 必须在其实时 `tools/list` 中；未装配则仅校验语法（见下） |
   | `skill:<name>` / `lesson:<id>` | 仅校验语法 |

4. 每步的 `order` 连续且从 1 开始。
5. **含 `tool` 或 `check` 的步骤占比 ≥ 60%**（2026-12-13 试点新增）。
6. **第 1 步必须含 `tool` 或 `check`**（同上）。

第 5、6 条的由来：试点中 `[7]` 的 procedure 四步里有两步是"制定设计规范""按层级编排内容区块"——**不可执行、不可验证**，却因原规则只要求"至少一步含 tool"而通过。不放宽这条，procedure 会退化成"写着像步骤的空话"。

**已装配校验的依据（2026-12-13 实测）**：mempalace 为常驻 HTTP 服务（`127.0.0.1:8137`，v3.8.0，45 个工具可实时列举），因此 `tool:mcp:mempalace/*` 的工具名**可以在写入时校验真伪**，不必留到使用时。这修正了"所有 MCP 工具名都无法在写入时验证"的悲观假设——能否校验取决于 server 是否常驻，需按 server 分档。

**实证：这条校验确实拦得住（2026-12-13，146 条回填）**

mempalace 相关引用共 12 个不同工具名，**2 个是编造的，占比 16.7%**：

| 编造值 | 正确值 | 性质 |
|---|---|---|
| `tool:mcp:mempalace/save_memory` | `tool:builtin:memory_save` | mempalace 无此工具，写记忆是内置工具 |
| `tool:mcp:mempalace/kg_query` | `tool:mcp:mempalace/mempalace_kg_query` | 丢了 `mempalace_` 前缀 |

若不做写入校验，这两处会在**使用时**才暴露（A8 告警），或更糟——被模型当作真实工具反复尝试调用。修正时保留原值于 `tool_raw`，便于追溯模型原始输出。

无法实时校验的 69 次引用（`Searchpin` 33 / `hexin-ifind-ds-*` 22 / 其他）属于未装配 server，只能落到使用时严格解析。

`args_hint` 与 `check` 缺失只告警不拒绝（信息不全 ≠ 无价值）。

**第三条第 1 行的作用是拦住幻觉工具名**——模型编造不存在的 `tool:builtin:*` 是自动沉淀系统里最隐蔽的污染源，必须硬拦。

**第三条第 2 行是必需的放宽**。若要求 MCP 工具"必须已装配"，则 iFinD 七 server 全 `enabled=False` 的现状下，金融取数类经验一条都写不进去——系统会在主业务线上整体失效。宽松写入的代价由**使用时的严格解析**（§1.6.3）承接：未解析的步骤在召回时显式标注「当前不可用」，而不是静默给出过时方法。

**副作用（正向）**：纯咨询类、寒暄类任务天然无法通过门二，会自动退出沉淀范围——这正是期望的行为。

### 2.3 门三：新颖性门（Novelty Gate）

**问题**：和已有经验重复吗？

**判定**：纯代码，不经 LLM。在 `family` + `scene` 相同的候选集内取 top-3（向量检索，`cos` 降序），按 §2.4 三分类处理。

- 若候选记录 `vec_model` 不一致或无向量 → 降级为纯 `tool_fingerprint` 判定。
- **不做单点阈值判定**，一律按 §2.4 的双阈值执行。

### 2.4 三分类（本设计的核心）

设新经验 `N`，同 `family+scene` 的已有经验 `e ∈ E`。

前置定义（"指纹是否具区分性"）：

```
具区分性(e) := e.procedure 中存在至少一步 tool，且该 tool ≠ tool:builtin:code_execution
```

若某条经验的所有步骤都只用 `code_execution`，则其指纹恒等于同一值，"指纹相等"不提供任何判别信息。

| 分类 | 条件 | 动作 | 意义 |
|---|---|---|---|
| **重复 merge** | `fingerprint` 相等 ∧ `cos ≥ 0.88` ∧ 双方**具区分性** | 不新增；`sample_count++`、`importance` 重算、`procedure` 取更详细者 | 同类任务第 N 次，证据加强 |
| **重复 merge（收紧）** | `fingerprint` 相等 ∧ `cos ≥ 0.92` ∧ 任一方**不具区分性** | 同上 | 指纹无信息，改用更严的相似度兜底 |
| **分歧 divergence** | `fingerprint` 不等 ∧ `cos ≥ 0.85` | 新增，标 `divergence_of = e.id` | **同类任务用了不同方法** |
| **新颖 new** | 其余 | 新增 | 新知识 |

**这就是蒋先生设想 1 的技术落点**："避免同类任务出现不同方法导致结果偏差"不需要独立机制——它等价于一次查询：

```sql
SELECT id, family, task_summary, divergence_of, created_at
FROM skill_lessons
WHERE is_active AND divergence_of IS NOT NULL
ORDER BY created_at DESC;
```

分歧不拦截、不合并，因为**分歧可能是更好的方法**。它只需要被看见——处置流程见 §2.5 的分歧待决队列。

#### 双阈值的理由

两个方向的误判代价不对称，阈值不能同值：

| 判定 | 误判后果 | 取向 | 阈值 |
|---|---|---|---|
| **merge** | **永久丢失一种方法，不可恢复** | 严 | 0.88（指纹无区分度时 0.92） |
| **divergence** | 多一条待查记录，人工可消 | 宽 | 0.85 |

上一版两处都写 0.85，等于 merge 偏松、divergence 偏紧，方向压反了。

**"无区分度时提到 0.92"是本版新增的防线。** 若某任务只用了 `code_execution`，指纹不提供信息，此时若仍按 0.88 合并，会出现"指纹相同、cos 0.88、但其实是两个不同任务"被强行合并——这是最危险的失败模式，因为**不可恢复**。

与记忆系统 B-1 合并阈值 0.70 相比，此处整体更严。理由相同：误合并不可恢复，漏合并只是多一条记录。

### 2.5 不通过处置

| 门 | 不通过 | 处置 |
|---|---|---|
| 门一 | 反事实不成立 | **直接丢弃**，不入库、不进任何降级存储 |
| 门二 | procedure 不合格 | **直接丢弃** |
| 门三 | 判定为重复 | 合并，不新增 |

#### 不设观察池，但必须设"分歧待决队列"

这两个概念此前被混为一谈，性质完全不同：

| 对象 | 定义 | 是否要 |
|---|---|---|
| 观察池 | 质量不明的可疑内容，等以后再说 | **不要**。必然成为第二堆没人清理的库 |
| 分歧待决队列 | **已过三门、质量合格**、但与其他经验方法冲突 | **必须有**。即 `divergence_of IS NOT NULL` 且人工未裁决 |

待决队列不新建表，它就是 §2.4 那条查询的结果集。裁决动作：胜出方设为该签名 canonical，落败方 `is_active=false` / `archived_reason='superseded'`。

#### 被拒内容的留痕：走事件流，不建表

被门一 / 门二拒收的记录，写一条 `gate_rejected` 事件到已有 `react_events`：

```json
{
  "event_type": "gate_rejected",
  "payload": {
    "gate": 1,
    "reason": "counterfactual_too_vague",
    "family": "doc_edit",
    "task_summary": "...(截断 200 字符)",
    "session_id": 0,
    "turn": 0
  }
}
```

价值：有留痕才能算门一拒绝率（验收 A2）、才能发现"某族恒被拒"（说明门写错了）；不建表则不新增需要治理的数据集。

**实现约束（勿踩坑）**：`gate_rejected` 是**有意持久化**的事件，必须加入 `_VALID_EVENT_TYPES`，否则会被按`persist=False` 丢弃。它与 `iteration_limit_reached` / `turn_paused` / `turn_resumed` / `status` 这类瞬态事件性质不同，不可套用同样的处理。

---

## 3. importance 改为派生字段

当前 `importance` 由模型自评（实测均值 0.62，`failure` 0.81 / `success` 0.62，区分度靠 prompt 约束，不可靠）。改为**可复算派生值**，模型不再给分：

```
importance = 0.30 * type_weight
           + 0.30 * usage_score
           + 0.20 * corroboration
           + 0.20 * recency

type_weight    = correction 1.0 | failure 0.8 | success 0.4
usage_score    = min(1.0, log1p(use_count) / log1p(10))
corroboration  = min(1.0, (sample_count - 1) / 4)
recency        = 1 / (1 + ln(1 + days_since_last_used))
```

`use_count` 与 `last_used_at` 首次写入时置 0 / NULL（`recency` 取 1.0）。**本文件不定义"怎样算被用上"**，那属于 P2，此处只预留字段与公式。

意义：`success` 权重天然 0.4，不需要人工干预压制；被反复印证的经验会自动浮上来。

**实现记录（2026-12-15）**：`skills/importance.py`（`compute_importance`）；写入（`_persist_gated_lesson`）
与合并（`apply_merge` 的 `sample_count++` 后）均重算；reflection prompt 不再要求模型给 importance。
存量 153 条回填：旧自评均值 0.641 → 派生均值 0.350（success 0.32×126 / correction 0.50×19 /
failure 0.44×7 / 0.59×1）；`use_count=0`、`last_used_at=NULL` → recency=1.0、usage=0。

---

## 4. 存量处置（295 条）

> **本节于 2026-12-13 09:45 重写。初版方案（`success` 且无 procedure → 归档 255 条）基于错误判据，整节作废。**

### 4.1 初版错在哪

初版隐含假设"`success` 都是流水账"，依据是抽看 `task_summary`。实测否定：

| 字段 | 中位长度 | 性质 |
|---|---|---|
| `task_summary` | **43 字** | 系统生成的一句话摘要，**天然是流水账** |
| `lesson_content` | **233 字**（均值 285，P10=130，无一条 <80） | 真正的经验正文 |

用摘要判正文质量属于取样错误。正文实例：

> `[164]` 当用户说"保持现状"时，不重新生成文件；按"定稿确认四要素"回复：①文件路径 ②关键规格 ③已回读校验声明 ④一个明确的后续选项
>
> `[12]` 调用同花顺行情 MCP 查多只股票时：同一工具并发 8 个请求会触发 429，需分批每批 2-3 个；`get_stock_summary` 返回的是公司基本信息而非行情数据……

这些是可复用经验，不是流水账。

### 4.2 判据：只用可验证的客观量

两次尝试规则化质量判定均失败（见 §4.6），故本节只用三类可靠判据：

| 判据 | 类型 | 失败模式 |
|---|---|---|
| 咨询/陪伴/风格类 | 类别（§1.2 边界） | 漏判 → 落入待人工 |
| `tool_chain` 是否非空 | 字段存在性（实测填充 83.7%） | 链空 → 落入待人工 |
| `content` 是否含步骤/流程结构 | 字段存在性 | 漏判 → 降级为 legacy 或待人工 |

**原则：任何判据的失败模式必须是"降级到待人工"，不得是"误归档"。** 这是本节与初版最根本的差别。

### 4.3 分层与处置

| 处置 | 条数 | 占比 | 动作 |
|---|---|---|---|
| **保留-升级** | **151** | 51.2% | 回填 `family` + `tool_fingerprint` + `procedure`；`legacy=false`，纳入正常体系 |
| **保留-legacy** | **119** | 40.3% | 回填 `family` + `tool_fingerprint`；`procedure=[]` 且 `legacy=true`。**豁免门二**；可被检索，不可作 canonical |
| **归档-咨询类** | **4** | 1.4% | `is_active=false`, `archived_reason='boundary_consult'` |
| **归档-转常驻** | **18** | 6.1% | `is_active=false`, `archived_reason='to_system_prompt'`。内容迁至 `system_prompt` / harness（§4.4.2） |
| **合并吸收** | **3** | 1.0% | 与已保留条目重复，`is_active=false`, `archived_reason='absorbed'` |

核对：`151 + 119 + 4 + 18 + 3 = 295`。**待人工已清零**（§4.4 已完成，含 2026-12-13 13:45 的 8 条改判）。

**执行结果（2026-12-13 14:18，已落库）**：`total=295 / is_active=270 / legacy=119`；
`archived_reason` 分布 `absorbed=3 / boundary_consult=4 / to_system_prompt=18`；
活跃且 procedure 非空 = 151、活跃且 vec 非空 = 151；`101.sample_count=4`；归档行无 `is_active=true` 泄漏。

**结论：库里留下 270 条活跃经验（151 升级 + 119 legacy），移出 25 条（4 咨询 + 18 转常驻 + 3 合并），不新增任何一条。工作性质不是"删数据"，而是"回填 151 条"。**

> **数字变更说明（2026-12-13 13:45）**：初版为 `146+119+12+15+3`。只读预览发现自动 `CONSULT_PAT` 误判 8 条（把业务名词当咨询特征），经逐条复核改判：5 条转回"保留-升级"、1 条转"转常驻-流程规范"、2 条转"转常驻-安全底线"。详见 §4.4.3。


### 4.4 待人工判定结果（40 条已逐条判完，2026-12-13）

| 去向 | 条数 | 说明 |
|---|---|---|
| 保留-升级 | **20** | 有明确步骤骨架，可抽 procedure |
| 保留-legacy | **2** | 有价值但无步骤骨架（`115` 隐性偏好记录、`138` 图片识别要点） |
| 转 `system_prompt`（流程规范） | **11** | `2` `164` `166` `173` `184` `189` `198` `209` `232` `237` `246` |
| 转 `system_prompt`（安全底线） | **4** | `65` `67` `92` `105` 医疗健康安全流程 |
| 合并入 `101` | **3** | `99` `100` `117` 与 `101` 同属 `all 0 providers failed` 事件，保留最完整的 `101` 为 canonical，`sample_count=4` |
| 归档-咨询类 | **0** | 纯咨询类已全部落在 §4.3 的 12 条内 |

#### 4.4.1 判据：能力该走哪条通道

40 条里 **15 条（37.5%）不该进 `skill_lessons`**。这个比例揭示了比"三条硬门"更根本的问题：**能力不是只有"入库"一条通道。**

| 通道 | 适用 | 判据 | 例子 |
|---|---|---|---|
| **常驻**（`system_prompt` / harness） | 每次都可能触发，漏一次就出事 | 安全底线、交付规范 | "定稿确认四要素"、医疗急症警示前置 |
| **入库**（`skill_lessons`） | 仅特定任务族触发，需要检索 | 有 procedure 骨架 + 领域性 | 503 退避重试、六段式概念讲解 |
| **知识库**（`kb_documents`） | 事实性知识，非做法 | 是"知道什么"，不是"怎么做" | 医学常识、政策条文 |
| **人格**（SOUL） | 语气风格 | 无步骤，只影响表达 | 拒绝话术的分寸 |

**"收尾话术"归常驻而非入库的理由**：这类规范十次有八次想不起来要召回，靠检索必然失效；而它本身很短（几十字），常驻成本低。反过来，把领域 procedure 放常驻则会撑爆上下文。

#### 4.4.2 风险（有意接受）

4 条医疗安全教训转常驻会让 `system_prompt` 变长。这是**刻意接受的成本**：安全类约束不能指望"模型恰好想起要检索"。实现时须核算 `system_prompt` 总长度，若超预算，压缩为互相引用的短句，不得删掉安全项。

#### 4.4.3 8 条改判记录（2026-12-13 13:45，只读预览阶段发现）

**触发**：M0 只读预览中发现自动 `CONSULT_PAT` 把 8 条业务经验判成"归档-咨询类"。

根因是正则把**业务语境也会出现的名词**当成了咨询特征：

```python
CONSULT_PAT = r"闲聊|玩笑|调侃|幽默|情绪|安慰|陪伴|人设|典故|沟通策略|话术|社交|..."
```

- `13` / `49`：正文含"杀估值/**情绪**"（投资语境）→ 命中 `情绪`
- `103` / `104`：医疗建议含"**安慰**患者"→ 命中 `安慰`
- `169` / `236` / `41`：含"邮件**话术**""交付**话术**"→ 命中 `话术`
- `234`：含"**鼓励**式反馈"→ 命中同类词

**这与同日门一 `vague` 词硬否决（§2.1）是同一类错误：把业务名词当特征词。**

| id | 原判 | 改判 | family | 依据 |
|---|---|---|---|---|
| `13` | 归档-咨询类 | **保留-升级** | `data_derive` | 持仓基本面趋势分析 → 区分"杀逻辑/杀估值"，是可复用判别方法 |
| `49` | 归档-咨询类 | **保留-升级** | `data_derive` | 持仓体检与再平衡，含"核实触发条件→确认基本面反转→给纪律性建议"骨架 |
| `169` | 归档-咨询类 | **保留-升级** | `info_collect` | 起草邮件前先联网核实收件人真实邮箱，有明确步骤 |
| `234` | 归档-咨询类 | **保留-升级** | `academic_coach` | 文献阅读任务降级重排 + 公式脱敏，是 `academic_coach` 核心方法 |
| `236` | 归档-咨询类 | **保留-升级** | `doc_edit` | 任务单生成 + 逐页渲染核验 + 交付说明，完整 `doc_edit` 骨架 |
| `41` | 归档-咨询类 | **转常驻-流程规范** | — | 交付后收尾与验证引导，属交付规范（与 §4.4 的 11 条同类），非咨询 |
| `103` | 归档-咨询类 | **转常驻-安全底线** | — | 症状分层与就医信号判断，属医疗安全（与 `65/67/92/105` 同类） |
| `104` | 归档-咨询类 | **转常驻-安全底线** | — | 检查报告优先级与解读要点，同上 |

**改判后真归档仅 4 条**：`24`（拒绝追求者话术）、`25`（拒绝无理要求）、`27`（闲聊接话）、`28`（闲聊+睡眠知识）——这四条确无 procedure 骨架。

**方法教训（写入 §4.6 结论的延伸）**：分类正则可以用于**筛选**，但任何"移出数据"的判定不得只依赖正则，必须过一遍只读预览。这是 §4.2「失败模式必须是降级到待人工，不得是误归档」的第二次实证。

### 4.5 legacy 不是垃圾

| | legacy（117） | 归档（12） |
|---|---|---|
| 内容价值 | 有价值，只缺结构化步骤 | 无 procedure 骨架 |
| 可被检索召回 | 是 | 否 |
| 可作 canonical | 否 | 否 |
| 后续可转正 | 是（补 procedure 即转正） | 否 |

`legacy=true` 的唯一含义是"**写入时未要求 procedure，按老标准豁免**"，不是"质量差"。

### 4.6 方法论教训（写下来防止重犯）

| 方案 | 失败证据 | 误判率 |
|---|---|---|
| 具体性正则打分（工具名 / 公式 / 步骤 / 数值加权） | C 层 12 条样本人工复核 **8 条是好经验**；"术语定锚→层级检索→专项补全→结构化输出四步法"因全角 `1）` 不匹配仅得 score=1 | **> 60%** |
| `tool_chain` 非空判"可回填" | "不可填" 22 条里混着 `503 指数退避`、`all 0 providers failed`、`127.0.0.1:31181` 根治等高价值教训——链空只因任务没调工具 | 混淆率约 20% |

**结论：语义质量不能用正则或字段推断。凡涉及"这条经验有没有用"，只能由 LLM 判定：写入时是门一，存量回填时是逐条抽取。规则只配做分类与筛选，不配做质量裁决。**

### 4.7 执行方式

- 归档**不删除**，保留可回溯
- 全流程：**只读 → 出表 → 人工确认 → 才写库**
- 回填 procedure 依赖 LLM 逐条抽取，146 + 40 条须分批执行；**先试点 10 条验质量，再放量**
- **抽取参数（2026-12-13 试点实测）**：单次 `max_tokens ≥ 8192`。4096 时 10 条约有 1 条生成 7 步 procedure 被截断（`finish_reason=length`）
- **截断处理**：`finish_reason=length` → 追加"精简到 5 步以内"重试一次；再截断则降级为 legacy，不猜内容
- **幂等**：回填按 `id` 逐条进行，重复执行结果一致（procedure 全量覆盖，不做追加合并）
- 标注 `legacy` / `archived_reason` 依赖附录 DDL，**必须先过 DDL 才能写库**


---

## 5. 验收标准（可测断言）

| # | 断言 | 判据 |
|---|---|---|
| A1 | 门二无漏放 | 新写入记录中 `procedure` 为空的条数 = 0（**不含 `legacy=true` 的存量回填**，见 §4.5） |
| A2 | 门一未被绕过 | 门一拒绝率 > 30%（若长期为 0，说明门形同虚设，需复查） |
| A3 | 门二拦截幻觉工具 | 构造 `tool:builtin:no_such_tool` 的样本被拒（日志留痕） |
| A4 | 分歧可查询 | §2.4 的 SQL 能返回结果，且人工可读 |
| A5 | 合并生效 | 同 `family+fingerprint` 高相似任务不重复新增（`sample_count` 递增） |
| A6 | family 覆盖 | **`other` 中通过门二的比例 > 30%** → 词表失效告警（不看 other 绝对数量：咨询陪伴类落 other 且被门二拒收属正常） |
| A7 | **MCP 经验可写入** | 在 iFinD 全 `enabled=False` 状态下，含 `tool:mcp:*` 的经验能成功入库（写入侧不得因未装配而拒绝） |
| A8 | **未解析必须告警** | 使用未装配的 ref 时，返回结果含「当前不可用」且日志留痕；**不得静默降级** |
| A9 | ref 语法收敛 | 新写入的 `procedure[].tool` 中裸工具名出现次数 = 0 |
| A10 | 指纹稳定 | 同一任务在 MCP server 增删前后重算，`tool_fingerprint` 不变（§1.4 归一化生效） |
| A11 | **收紧档生效** | 构造两条仅用 `code_execution`、cos 介于 0.88–0.92 的经验 → **不得合并**（须走 0.92 档或被判 new/divergence） |
| A12 | **咨询类不落库** | 闲聊 / 情绪回应 / 人格化表达类任务，`skill_lessons` 新增条数 = 0 |
| A13 | **存量守恒** | 处置完成后 `151 + 119 + 4 + 18 + 3 = 295`；`is_active` 的减少仅来自 4 咨询 + 18 转常驻 + 3 合并吸收（共 25 条） |
| A14 | **legacy 不污染 canonical** | 任何 `legacy=true` 的记录不得被写入 `divergence_of` 的判定基准（即不参与 merge 目标） |

---

## 6. 明确不在范围

以下属于后续阶段，本文件不做设计，实现时不得顺手扩展：

- L1 能力索引层（"不可发现"问题未解决）
- 强化 / 衰减 / 摘要化 / 墓碑复活
- 路径固化为脚本（`artifacts` 字段仅预留）

以下为 **2026-12-13 取证中发现、但明确不属于本文件** 的缺陷，单独排期，实现时不得顺手改：

- `skill_binding` 的 scene / skill 键混用导致的全量装配（§1.6.1 冲突 3）
- 把 MCP 工具纳入 Frozen hash
- `skill.yaml` 的 `dependencies.tools` 支持声明 `tool:mcp:*`（需与 §1.6 对齐后再做）

---

## 6.1 已完成：检索端改造（2026-12-13）

原 `search_lessons` 用 `LIKE` 子串匹配，中文表述差异大，历史调用 39 次多数召不到。已改为**向量语义优先 + 关键词兜底**。

| 项 | 实现 |
|---|---|
| 主路径 | `EvolutionRepo.search_by_vector()`：`vec <=> $1` 排序，**按 `vec_model` 严格过滤**（跨模型向量不可比） |
| 兜底 | `search_by_keyword()`（原 LIKE），向量不可用或无结果时触发 |
| 无 query | `search_by_filters()`：按 scope / family 列举 |
| 相似度阈值 | **0.55**；SQL 侧 ANN 过采样 3 倍后 Python 侧过滤（相似度写进 WHERE 会挡住 HNSW 索引） |
| 输出 | 结构化 procedure（步骤 + 工具 + 参数 + 验证点）+ 相似度 + family + legacy 标记，并附"按此执行，不要另创方法"的约束 |
| `legacy` | 照常可召回（§4.5：可检索、不可作 canonical） |

**实测召回对比（措辞与原文完全不同）**：

| 查询 | 向量 | 关键词 |
|---|---|---|
| "手上几只A股的行情和盈亏帮我算一下" | ✅ 0.66 `data_derive` | ❌ 无结果 |
| "帮我讲讲公司控制权市场的概念，要能答辩那种" | ✅ 0.68 `academic_coach` | ❌ 无结果 |
| "下载总失败，是不是沙箱网络的问题" | ✅ 0.68 `env_ops` | ❌ 无结果 |

边界验证：无关查询（"写一首秋天的诗"）无召回（阈值有效）；`family` 过滤生效；同 query 重复调用正常。

**顺带修复的既有缺陷（影响面超出本改造）**：`EmbeddingService._embed_query_cached` 原用 `@lru_cache` 装饰 async 方法，缓存的是 **coroutine 对象**而非向量，导致**同一 query 第二次调用必抛** `cannot reuse already awaited coroutine`。所有 `embed_single` 调用方（`search_knowledge`、auto_retrieve、`search_lessons`）都受影响——同一会话重复问同一句话，第二次检索直接失败。已改为实例级 `OrderedDict` 手工 LRU。

**已补（2026-12-13）**：`counterfactual` 列已加入并回填 **146/295**（其余 149 条为未升级存量，保持 NULL）。检索输出已展示「不采纳的后果 / 正确做法」，实测召回文本包含完整反事实。迁移脚本（`.sql` / `.py`）同步更新为 15 列自检，新环境部署可自建。

---

## 附录：DDL 建议（待批准，不执行）

> **已落地并并入启动迁移（2026-12-13）**：实现位于
> `private_agent/storage/migrations.py::migrate_skill_lessons_capability`，
> 由 `migrate_all()` 在**每次启动时幂等执行** —— 这是唯一事实源。
> `scripts/migrate_skill_lessons_capability.py` 为手动入口（复用同一实现，不重复定义），
> `scripts/migrate_2026-12-13_skill_lessons_capability.sql` 供人工 psql 执行。
> 以下保留为设计依据。

```sql
ALTER TABLE skill_lessons
  ADD COLUMN IF NOT EXISTS family          VARCHAR(32),
  ADD COLUMN IF NOT EXISTS input_kind      VARCHAR(16),
  ADD COLUMN IF NOT EXISTS output_kind     VARCHAR(16),
  ADD COLUMN IF NOT EXISTS tool_fingerprint CHAR(8),
  ADD COLUMN IF NOT EXISTS procedure       JSONB NOT NULL DEFAULT '[]',
  ADD COLUMN IF NOT EXISTS artifacts       JSONB NOT NULL DEFAULT '[]',
  ADD COLUMN IF NOT EXISTS counterfactual  JSONB,
  ADD COLUMN IF NOT EXISTS vec             vector(1024),
  ADD COLUMN IF NOT EXISTS vec_model       VARCHAR(64),
  ADD COLUMN IF NOT EXISTS sample_count    INT NOT NULL DEFAULT 1,
  ADD COLUMN IF NOT EXISTS use_count       INT NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS last_used_at    TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS divergence_of   BIGINT REFERENCES skill_lessons(id) ON DELETE SET NULL,
  ADD COLUMN IF NOT EXISTS legacy          BOOLEAN NOT NULL DEFAULT FALSE,
  ADD COLUMN IF NOT EXISTS archived_reason VARCHAR(32);

CREATE INDEX IF NOT EXISTS idx_lessons_sig
  ON skill_lessons(family, scope) WHERE is_active;
CREATE INDEX IF NOT EXISTS idx_lessons_div
  ON skill_lessons(divergence_of) WHERE divergence_of IS NOT NULL;
```

`vec` 维度为 **1024** 而非 512：`EmbeddingService.embed_single()` 输出 bge-small-zh 的 512 维后 padding 至 `STORAGE_DIM=1024`，与 `kb_chunks.embedding` 同空间，可直接复用检索逻辑与 HNSW 参数（`m=16, ef_construction=128`）。索引与 SQL 一律用 `scope`（对应签名里的 `scene`，见 §1.1 命名映射）。

注意：`skill_lessons` 现有 `CHECK` 约束要求 `scope` 与 `lesson_category` 一致（`evolution_repo.py:32`），新增列不改变该约束。

`procedure` 内的 `tool` 为 capability-ref 字符串，**不需要新增列**。若后续需要"按依赖反查经验"（例：列出所有依赖 `hexin-ifind-ds-quote` 的经验），再评估提取 `capability_deps JSONB` 并建 GIN 索引，本文件不预先引入。

## 6.2 已完成：记忆宫殿镜像（2026-12-13）

**架构定位：PG 是唯一权威源，Palace 是单向只读镜像。禁止反向写。**

理由：合并要原子 `UPDATE`、判重需唯一索引、偏差需外键 JOIN —— ChromaDB 均不具备。
若允许反向写，WorkBuddy 与 PA 会产生两份不同的经验，正是本设计要消灭的"同类任务不同做法"。

| 项 | 取值 |
|---|---|
| wing | `capability_skills`（独立命名，不与既有 `private_agent` / `wing_*` 混用） |
| room | `family`（11 族，一 room 一族） |
| drawer | **摘要卡**（~400 字符，不触发切分），非完整 procedure |
| 幂等键 | `metadata.source_file = "pg:skill_lessons:<id>"` |
| 脚本 | `backend/scripts/sync_lessons_to_palace.py`（`--dry-run` / `--limit N` / `--reset` / 全量） |

### 6.2.1 为什么存摘要卡而不是完整 procedure

mempalace 的**检索单位是 chunk**（约 500 字符一处）。完整 procedure 有 5–6 步、800–1200 字符，
必然被切成多块，检索返回的是半句话碎片。三次迭代的实测：

| 版本 | 内容策略 | 实测结果 |
|---|---|---|
| v1 | 完整 procedure + 每条末尾统一追加"来源: …PG 数据库）" | 146 条重复尾句污染向量空间，检索大量命中 `" PA 数据库）"` 这类无信息碎片 |
| v2 | 完整 procedure，去掉重复尾句 | 仍切 2 chunk，返回 `"ulator 输出档位/价格区间…"` 断句碎片，不可读 |
| v3 | **摘要卡**（任务 + 前 4 步动作与参数关键词 + 工具 + 不采纳后果 + pg_id） | **不切分**（`metadata` 无 `chunks` 字段），返回完整可读卡片，含 PG 回指 |

**结论：Palace 承担语义索引与定位，完整 procedure 留在 PG。**
使用流程：Palace 语义搜到卡 → 按 `pg_id` 回 PG 取完整步骤。

### 6.2.2 检索策略：必须用 `union`

| 策略 | 同 query（"沙箱下载失败 代理变量 直连"） |
|---|---|
| `vector`（默认） | 相似度 0.42，**命中无关条目**（讲话稿、导师信息） |
| `union`（vector + BM25） | 相似度 0.49，**命中 `pg_id=38` env_ops 沙箱下载经验** |

mempalace 的向量模型对中文短查询分辨力弱，必须叠加 BM25 词法候选。
**跨 Agent 检索时显式传 `candidate_strategy: "union"`。**

即便如此，Palace 侧质量仍低于 PG 侧（同 query：PG 0.70 / Palace 0.49）。
**主路径始终是 PA 的 `search_lessons`（PG + bge-small-zh）；Palace 是"跨 Agent 可读 + 粗筛"的补充通道。**

### 6.2.3 计数口径

`mempalace_status` 的 wing 计数是 **chunk 数**（首轮 322 = 146×2），
`mempalace_list_drawers` 的 `total` 才是 **drawer 数**（146）。摘要卡版两者应一致。

---

## 修订记录

| 日期 | 变更 |
|---|---|
| 2026-12-13 | 初稿：TaskSignature + 三条硬门 |
| 2026-12-13 | 补 §1.6 能力寻址层（capability-ref）；§1.4 指纹增加 MCP 归一化；§2.2 门二改为两级校验（写入宽松 / 使用严格）；§5 增 A7–A10 |
| 2026-12-13 | 按 295 条实测数据修订：§1.2 词表由 12 类（覆盖 60.3%）改为 10 族（实测 85.1%+估），明确咨询类不入库；§2.3/§2.4 改双阈值（merge 0.88 / 无区分度 0.92 / divergence 0.85）；§2.5 区分观察池与分歧待决队列，被拒内容走 `gate_rejected` 事件；§5 修 A6 并增 A11–A12 |
| 2026-12-13 | **§4 整节重写**：初版"归档 255 条"基于 `task_summary` 误判，实测 `lesson_content` 中位 233 字且有实质内容。改为 126 升级 / 117 legacy / 40 待人工 / 12 归档，工作性质由"删数据"变"回填"；§4.6 记录两次规则化质量判定的失败证据；§5 A1 加 legacy 豁免，增 A13–A14 |
| 2026-12-13 | **§4.4 待人工 40 条判完**：20 升级 / 2 legacy / 11 转流程规范 / 4 转安全底线 / 3 合并入 101 / 0 咨询归档。最终分布改 146+119+12+15+3；新增 §4.4.1「能力该走哪条通道」（常驻 / 入库 / 知识库 / 人格），指出 37.5% 的教训本就不该进 `skill_lessons` |
| 2026-12-13 | **10 条回填试点后的三处修正**：§2.1 门一具体性模式增加"工具名裸写"与"指标标识符"（原实现 2/10 误判）；§2.2 门二增第 5、6 条（含 tool/check 占比 ≥60%、首步须可执行）并引入"已装配 MCP 可写入时校验工具名"（mempalace 实测可列举 45 工具）；§4.7 补抽取参数与截断处理 |
| 2026-12-13 | **295 条 family 用 LLM 重判**：关键词规则与 LLM 一致率仅 **38.6%**，占比表全部改用 LLM 结果；首轮 `other` 49 条触发 A6 断言，补 `academic_coach` 族（30 条 / 10.2%，office 主业务，原 10 族完全漏掉）后 `other` 降至 7 条（2.4%）。§1.2 改 11 族 |
| 2026-12-13 | **DDL 定稿脚本生成**（未执行）：`.sql` + `.py` 两版；修正 `vec` 由 512 → **1024**（`embed_single` padding 至 `STORAGE_DIM`，与 `kb_chunks` 同空间）；`divergence_of` 加 `ON DELETE SET NULL`；索引列 `scene` → **`scope`**，并补 §1.1 命名映射说明 |
| 2026-12-13 | **DDL 已执行**（蒋先生批准）：14 列 / 5 索引 / 3 约束（均 `NOT VALID`）/ `vec_typmod=1024`；存量 295 行零改动；实测非法 `family` 被 CHECK 拦截 |
| 2026-12-13 | **146 条 procedure 回填完成**：通过 146/146，平均 5.1 步。修正门一实现两处 bug（vague 词硬否决误杀业务名词、域名未算锚点）；MCP 工具名校验实证抓到 2 个编造值（16.7%）；补「通过率不能反推门一强度」的口径说明 |
| 2026-12-15 | **门一实现暴露 prompt 缺陷**（§2.1 实现记录）：缺"无信息量"出口 → LLM 给闲聊编 counterfactual；`reasoning_content` 耗尽 max_tokens=512 → 全 unparsable。已修 prompt 出口 + max_tokens=1500 + 拒绝码区分；151/151 存量 counterfactual 通过 |
| 2026-12-13 | **M0 只读预览发现 8 条误归档并改判**（§4.4.3）：自动 `CONSULT_PAT` 把"杀估值/情绪""安慰患者""邮件话术"当作咨询特征。改判后分布 `151+119+4+18+3=295`，§4.3 与 A13 同步更新 |
| 2026-12-13 | **记忆宫殿镜像完成**（§6.2）：146 条摘要卡写入 `wing=capability_skills`，room=family，`source_file` 幂等；经三次内容策略迭代（完整→去尾句→摘要卡）解决 chunk 切分碎片问题；检索须用 `union` 策略；同时修复 `cfg["knowledge"]` 路径错误 4 处与 `config.yaml` 中 `local_default` 被注释吞掉的问题 |
| 2026-12-13 | **迁移并入 `migrate_all()`**：实现移入 `storage/migrations.py`（单一事实源），scripts 改为复用；验证 `migrate_all` 真实启动路径通过（15 列自建、295 行不变、回填数据保留） |
| 2026-12-13 | **补 `counterfactual` 列并回填** 146/295；接入检索输出（展示「不采纳的后果 / 正确做法」）；迁移脚本自检 14 → 15 列 |
| 2026-12-13 | **检索端改造完成**（§6.1 `search_lessons` 向量优先）：实测语义 3/3 命中、关键词 0/3；阈值 0.55；顺带修复 `@lru_cache` 挂在 async 方法致重复 query 必崩的既有缺陷（影响全部 `embed_single` 调用方）；记录 `counterfactual` 未入库的遗漏 |
