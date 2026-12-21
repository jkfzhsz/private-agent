# 能力沉淀契约 开发计划

- **依据**：`docs/spec-2026-12-13-task-signature-and-gates.md`（定稿 725 行，A1–A14）
- **日期**：2026-12-13
- **状态**：待批准，未开工
- **策略**：挖深不拓宽。本计划只实现 spec 已定义内容，不顺手扩展（§6 排除项单列）

---

## 0. 现状基线（已完成，勿重做）

2026-12-13 已落地并验证的部分，是本计划的地基：

| # | 交付 | 位置 |
|---|---|---|
| 1 | 15 列 schema + 5 索引 + 3 约束（NOT VALID），并入启动迁移 | `storage/migrations.py::migrate_skill_lessons_capability` |
| 2 | 295 条 family 判定（11 族，LLM 判定，规则一致率仅 38.6%） | 落库 146 条，其余在 `logs/_family_llm.json` |
| 3 | 146 条 procedure 回填 + 向量 + 反事实入库 | `skill_lessons`（146 条 family/procedure/vec/counterfactual 齐全） |
| 4 | 检索端改造：向量优先 + 关键词兜底 | `skills/evolution_repo.py::search_by_vector/search_by_filters`、`tools/builtins/search_lessons.py` |
| 5 | `importance` 未动、`sample_count=1`、`legacy=false` | 全部 146 条初始态 |
| 6 | 记忆宫殿镜像 146 条摘要卡（v3，不切分） | `scripts/sync_lessons_to_palace.py`，wing=`capability_skills` |

**已修但需记住的既有缺陷**（避免重犯）：
- 门一具体性不得用 vague 词硬否决；域名算锚点
- `@lru_cache` 不得装饰 async 方法（`embed_single` 已改 OrderedDict）
- `cfg["knowledge"]` 路径不存在，统一用 `cfg["kb"]`
- `mempalace_list_drawers` 的 `limit` ≤ 100

---

## 1. 范围

**覆盖**：spec §1（签名与 ref）、§2（三门 + 处置）、§3（importance）、§4.3–§4.5（存量剩余处置）、§5（A1–A14）。

**不做**（spec §6 明确排除，实现时不得顺手做）：
- L1 能力索引层
- 强化 / 衰减 / 摘要化 / 墓碑复活
- 路径固化为脚本（`artifacts` 只存不消费）
- `skill_binding` 的 scene/skill 键混用 bug
- 把 MCP 纳入 Frozen hash
- `skill.yaml` 声明 `tool:mcp:*`

---

## 2. 阶段划分

### M0：存量处置收尾（先冻结数据面）— ✅ 已完成 2026-12-13 14:18

**为什么最先做**：不依赖任何新代码，只需 UPDATE + 一次 `system_prompt` 变更；做完即让 A13（守恒）达标，后续所有开发都建立在"数据已定型"的基础上，避免边改代码边改数据。

| 子项 | 动作 | 条数 |
|---|---|---|
| M0-1 | `UPDATE family`（用 `_family_llm.json` 的 295 条判定） | 149 条待补 |
| M0-2 | legacy 标注：`procedure='[]'`、`legacy=true` | 119 |
| M0-3 | 归档咨询类：`is_active=false`、`archived_reason='boundary_consult'` | 12 |
| M0-4 | 转常驻：内容迁至 `system_prompt`/harness 后 `archived_reason='to_system_prompt'` | 15 |
| M0-5 | 合并吸收：`is_active=false`、`archived_reason='absorbed'`；`101` 保持 canonical 且 `sample_count=4` | 3 |

**验收**：A13 `151 + 119 + 4 + 18 + 3 = 295`；`is_active` 减少恰好 25 条（4+18+3）。

**执行结果**：`active=270 / legacy=119 / absorbed=3 / boundary_consult=4 / to_system_prompt=18`，`101.sample_count=4`，全部核对通过。转常驻内容压缩为 9 条通则 1229 字符（约 614 token），存于 `config/prompt_segments/delivery_and_safety.md`，由 `core/prompt_segments.py` 注入 system prompt。

**风险（需单独批准）**：M0-4 会改动 `system_prompt`。15 条中 4 条是医疗安全底线，必须保留；其余 11 条是交付流程规范。须先核算 `system_prompt` 长度预算，超预算则压成互相引用的短句，**不得删安全项**（spec §4.4.2）。

---

### M1：能力引用层（capability-ref）— ✅ 已完成 2026-12-15

**为什么第二**：三门全部依赖 ref 校验；A3 / A7 / A8 / A9 / A10 都落在这一层。这是地基。

**交付**

| 文件 | 内容 |
|---|---|
| `core/capability_ref.py`（新） | `CapabilityRef` dataclass；`parse(text)`；`format()`；`validate_syntax()`；`normalize_for_fingerprint()`（MCP → `tool:mcp:*`） |
| `core/capability_registry.py`（新） | 内置工具名单（读 `ToolRegistry._builtins`）；**MCP server 列表从合并后配置动态读**（`config_runtime` 覆盖 `config.yaml`，60s TTL）；常驻 server 实时 `tools/list`，未装配标 `unresolved_no_server` |
| `core/capability_ref.py` | `resolve(ref) -> Resolved \| Unresolved(reason)`：内置查注册表；MCP 已装配则查实时名单，未装配返回 `unresolved_no_server` |

**关键约束**
- 写入宽松：`tool:mcp:*` 未装配**照常通过**（否则 iFinD 全 `enabled=False` 时金融经验永远写不进）
- 使用严格：解析失败返回原因，**不整体作废经验**，只降级该步
- `*` 通配禁止写入 ref（只在 `skill_binding` 出现）

**验收**：A3、A7、A9、A10
**依赖**：无

**完成记录（2026-12-15）**：
- 交付：`core/capability_ref.py`（parse/format/normalize_for_fingerprint）+ `core/capability_registry.py`
  （`CapabilityRegistry` / `Resolution` / `collect_local_tool_names`）
- 本地工具 **47 个** = 扫描 builtins 包 43 个 + 4 个函数内动态构造（delegate_subtask / mission_create / mission_status / mission_control）
- MCP server **动态读合并配置**（`load_config_with_overrides`）——实测 10 个：mempalace / Searchpin / 7×`hexin-ifind-ds-*-mcp` / codegraph
- live 工具名：`live_tools_provider` 注入点，默认读 `MCPToolManager._tools_cache`（不主动连；缓存缺失 → `mcp_unverified`）
- 测试：`tests/test_capability_ref.py` + `tests/test_capability_registry.py` **48 passed**
- 存量核对（151 条活跃 procedure，743 个 tool ref）：
  - 语法合法率 **100%**（A9 现状达标）
  - `builtin_unknown = 0`（存量无幻觉内置名）
  - resolved_now 617；**39 次 MCP 引用指向不存在的 server**（`hexin-ifind-ds-quote` 24 / `-financial` 9 / `-report` 3 / `qcc` 3）——回填时白名单不准的遗留，
    按 §1.6.3 写入宽松通过、使用侧会 `mcp_unconfigured` 告警（A8 承接）
- **新事实**：iFinD 7 server 现在 `enabled=True`（与旧记忆"全 False"不符）；实际 id 带 `-mcp` 后缀

---

### M2：TaskSignature 生成 + 存量 io/vec 迁移 — ✅ 已完成 2026-12-15

**交付**

| 文件 | 内容 |
|---|---|
| `skills/signature.py`（新） | `TaskSignature` dataclass（family/scene/input_kind/output_kind/tool_fingerprint/vec/vec_model） |
| 同上 | `infer_io_kind(tool_calls)`：从 `file_read/file_write/code_execution` 参数扩展名推导（**代码推导，不由模型填**） |
| 同上 | `compute_fingerprint(refs)`：`set` + `sorted` + sha1[:8]，排除只读侦查类 |
| 同上 | `classify_family(task)`：LLM 判定（复用已验证 prompt），带 LRU 缓存 |
| 同上 | `vec_coarse`（任务开始，`embed(user_message)`）与 `vec`（写入前，`embed(canonical_text)`）**分开** |

**关键约束**
- 召回用宽键、合并用严键，不共用（spec §1.5）
- **server 清单必须从 `config.tools.mcp.servers[].id` 动态读取，禁止硬编码**（见下）

**已知事实偏差（2026-12-13 实测，勿再犯）**

回填 146 条时我给模型的 server 白名单是 `hexin-ifind-ds-quote` / `-financial` / `-report`，
而**运行时实际 server id 是 `hexin-ifind-ds-stock-mcp` / `hexin-ifind-ds-news-mcp`**
（从 `tool_chain` 的 `mcp__{server}__{tool}` 前缀实测确认）。

后果：
1. 已入库经验里 `tool:mcp:hexin-ifind-ds-quote/*` 这类 ref 指向**不存在的 server**。
   写入时因"未装配只校验语法"而通过（符合 §1.6.3 设计），但使用时会解析失败 → 正好由 A8 的
   「当前不可用」告警承接，不会静默给错方法。
2. 若 `capability_registry` 也硬编码，A3/A10 在真实配置变更时会失效。

**因此 M1 的 `capability_registry` 必须：**
- server 列表读**合并后配置**（`config_runtime` 覆盖 `config.yaml`），带 60s TTL 缓存
- 工具名清单：常驻 server（mempalace）实时 `tools/list`；未装配（iFinD 七 server）标 `unresolved_no_server`
- 单测须覆盖"配置里的 server id 与硬编码样例不一致"这一情形

**验收**：A10（MCP server 增删前后指纹不变）
**依赖**：M1

**完成记录（2026-12-15）**：
- 交付 `private_agent/skills/signature.py`：`TaskSignature` / `canonical_text` / `compute_fingerprint` /
  `infer_io_kind` / `classify_family` / `build_signature` / `coarse_vec` / `make_default_llm_call`
- 测试 `tests/test_signature.py` **32 passed**
- `infer_io_kind` 纯代码推导（file_read/http_request → input；file_write/render_preview/code_execution → output；
  多输入 → `mixed`；输出按 `_OUTPUT_PRIORITY` 取最重；无文件 → `text/answer`）
- `classify_family` 受控 12 族（含 `academic_coach`，剔除已删的 `consult_qa`）；非法/失败一律回落 `other`；LRU 512
- 真实 LLM 验证 3/3：翻译→`doc_translate`、持仓分析→`data_derive`、概念讲解→`academic_coach`
- `compute_fingerprint`：排除只读侦查类、MCP 归一 `tool:mcp:*`、无序 sha1[:8]、空集 → `None`
- **⚠️ 待处理的存量不一致**：spec §1.1 的 `canonical_text` 是三段 `family | output_kind | summary`，
  而 2026-12-13 回填时算的是两段 `family | summary`；且存量 `output_kind/input_kind` 列全为 NULL。
  已在 2026-12-15 完成存量迁移（`scripts/migrate_2026-12-15_io_kind_and_revec.py`）：
  - 推导：procedure（tool+args_hint）优先 → `answer` 时正文关键词兜底（doc_edit 17/25 answer → docx 11）
  - 分布：`report_text 61 / answer 51 / docx 28 / code 8 / xlsx 2 / pptx 1`
  - 151 条按三段 canonical 重算 vec → 校验 151/151、1024 维
  - 检索质量未退化：三条测例 0.64 / 0.66 / 0.70（迁移前 0.66 / 0.68 / 0.68）
  - 坑：asyncpg 不能把 list 绑到 `::vector`（expected str）→ 必须传 `"[...]"::text::vector` 字面量

---

### M3：三条硬门 + GatePipeline — ✅ 已完成 2026-12-15

**交付**

| 文件 | 内容 |
|---|---|
| `skills/gates.py`（新） | `GatePipeline.check(signature, draft) -> (decision, payload)` |
| 同上 | `gate_counterfactual`：LLM 生成 + 4 条校验（**按 spec 修正版**：裸工具名/域名算锚点、不用 vague 硬否决） |
| 同上 | `gate_executability`：6 条校验（含占比 ≥60%、首步须可执行）+ 分级 ref 校验 |
| 同上 | `gate_novelty`：同 `family+scene` top-3 向量检索 → 三分类 |
| 同上 | `three_way_classify`：双阈值（merge 0.88 / 无区分度 0.92 / divergence 0.85） |
| 同上 | `具区分性(e)`：存在非 `code_execution` 的工具步骤 |

**关键约束**
- 门一/门二**不通过直接丢弃**，不设观察池（spec §2.5）
- 门三 merge 时 `procedure` 取更详细者、`sample_count++`
- divergence 只标 `divergence_of`，**不拦截不合并**
- legacy 记录不得作 merge 目标（A14）

**验收**：A1、A2、A5、A6、A11、A12、A14
**依赖**：M1、M2

**门三完成记录（2026-12-15）**：
- `private_agent/skills/gates.py`：`Candidate` / `NoveltyDecision` / `is_discriminating` /
  `three_way_classify`（纯函数）/ `fingerprint_only_classify`（降级）/ `gate_novelty`（SQL top-3）/
  `apply_merge`（sample_count++ + procedure 取更详细者）
- 阈值 0.88（双方具区分性）/ 0.92（任一方不具区分性）/ 0.85（divergence）
- 测试 `tests/test_gate_novelty.py` **26 passed**（含 A11 收紧档 0.88–0.92 不合并、A14 SQL `NOT legacy`、降级、apply_merge）
- **bug（真实库验证暴露）**：asyncpg 读 `vec` 列返回字符串 `'[...]'`；`_vec_literal` 当 list 遍历 → `could not convert string to float: '['` → 静默降级指纹。已兼容 str 输入
- **真实数据验证**：`285 → divergence(287, cos=0.900)`；`203/285 self-merge cos=1.0 (0.88 档)`；
  全库 top1 cos 分布 `n=144 max=0.900 ≥0.85:2 p50=0.700`（loop 内 285↔287 一对，其余为不同任务 → new 合理）
- both-None 指纹：跳过候选（既不 merge 也不 divergence）——测试抓到的语义边界

**门二完成记录（2026-12-15）**：
- `gates.py` 追加：`GateResult`（passed/failures/warnings）、`gate_executability(procedure, registry=, local_tool_names=)`
- 六条全实现：非空 / action≥8 / 至少一步合法 ref（分轨校验）/ order 连续从 1 / 含 tool|check 占比 ≥60% / 首步必须含 tool|check
- 分轨：builtin 必须存在（A3 拦幻觉）；mcp 语法 + 可连时校验 live 名单（`mcp_tool_unknown` 拒绝），未装配宽松通过（A7）；skill/lesson 仅语法
- args_hint / check 缺失只告警不拒绝
- 测试 `tests/test_gate_executability.py` **33 passed**（含 60% 边界、A3、宽松 MCP、fake registry 严格路径）
- **真实数据：151/151 条活跃 procedure 全部通过**（回填时的两门校验与现门二一致），13 条 warnings（args_hint/check 缺失）

**门一完成记录（2026-12-15）**：
- `gates.py` 追加：`Counterfactual`、`counterfactual_similarity`（difflib）、`_anchor_kinds`、
  `_vague_only`、`validate_counterfactual`、`generate_counterfactual`、`gate_counterfactual`
- 四条硬校验：非空≥12 / similarity<0.90 / 锚点（工具名裸写·capability-ref·调用·数值·标识符·域名）/
  空泛词只用于无锚点归类（不硬否决）
- **测试 `tests/test_gate_counterfactual.py` 35 passed**；全部门/M1/M2 测试 **174 passed**
- **真实 LLM 端到端**：下载代理 PASS、闲聊 FAIL(`counterfactual_missing`)、论文翻译 PASS
- **prompt 缺陷（实测抓到）**：初版缺"无信息量"出口 → 闲聊也编 `get_weather()`/`api.openweathermap.org`，3/3 PASS
  → 加出口 + "不要编造"指令后闲聊被拒 ✓
- **`reasoning_content` 耗尽 token**：`max_tokens=512` 全 unparsable → 判定类改 1500
- 拒绝码区分：`counterfactual_missing`（明确无信息量，不重试）vs `counterfactual_unparsable`（损坏，可重试）
- **存量校验 151/151**（补写 5 条缺失 counterfactual，并修 `_backfill_apply.py` 漏列）

**GatePipeline 完成记录（2026-12-15）**：
- private_agent/skills/gate_pipeline.py：LessonDraft / GateDecision / GatePipeline.check(draft, conn)
- 门一 → 门二 → 签名 → 门三；决策 add / merge / divergence / drop；异常落 drop(code=pipeline_error) 绝不阻断对话
- 测试 tests/test_gate_pipeline.py 13 passed（首轮 1 失败=classify_family 缓存跨测试污染，已用 clear_family_cache 隔离）
- M1–M3 合计 174 passed

---

### M4：写入链路接入（首个可运行闭环）— ✅ 已完成 2026-12-15（活体验证通过）

**交付**

| 文件 | 改动 |
|---|---|
| `core/react_loop.py:2495` 附近 | `EvolutionRepo.add()` 前插 `GatePipeline.check()`；按 decision 分支（add / merge / divergence / drop） |
| 同上 | 失败写 `gate_rejected` 事件（`gate`/`reason`/`family`/`task_summary[:200]`/`session_id`/`turn`） |
| `core/events.py`（或 `_VALID_EVENT_TYPES` 所在处） | 加入 `gate_rejected`（**必须持久化**，勿按瞬态事件丢弃） |

**关键约束（最重要）**
- **门失败不得阻断对话**：整段 try/except 包裹，异常降级为"不沉淀 + 日志"，绝不抛出到主循环
- 门一需一次 LLM 调用：加超时（≤15s）与失败降级（超时 → 丢弃该次沉淀，不重试整个流程）
- 事件写入失败静默

**验收**：A1、A2、A3（留痕）、A5、A12
**依赖**：M3

**M4 接入记录（2026-12-15）**：
- storage/react_events.py：_VALID_EVENT_TYPES 加 gate_rejected（有意持久化）
- core/reflection.py：ReflectionResult 加 procedure/counterfactual；两个 prompt 模板加 procedure（必须 capability-ref、≥60% 含 tool/check、首步含、order 连续）+ counterfactual + 无做法出口（闲聊→procedure []、cf 空、content 空）；_parse_reflection_response 解析新字段
- skills/evolution_repo.py：SkillLesson 加 input_kind/output_kind/vec/vec_model/divergence_of；add() INSERT 扩 19 列（vec ::text::vector 字面量）
- core/react_loop.py：_maybe_reflect 改走 _persist_gated_lesson（drop→gate_rejected 事件 / merge→apply_merge / add|divergence→add 全字段）；_get_gate_pipeline() 懒构造缓存
- 测试 tests/test_m4_write_path.py 9 passed；M1–M4 合计 196 passed
- 真实 LLM 验证：Word 日期统一任务 → 4 步 procedure + 带锚点 cf → 门一/门二 PASS；今天天气怎么样 → procedure=[] + cf 空 → 门一/门二 FAIL（A12 ✓）
- 实测抓到 prompt 缺陷：初版无无做法出口 → 闲聊判 failure 并编造 tool:mcp:weather/...（未装配宽松放行）→ 已加出口
- **活体验证（2026-12-15 10:30 重启后，经真实 WS /ws 发消息）**：
  - add 路径：（office/other/success，4 步 procedure，cf+vec 齐，fp=b3363e03，1024 维，importance=0.55）；「今天天气怎么样」→ id=299（info_collect，4 次真实工具调用）
  - drop 路径：陪伴类「今天有点累，随便聊聊吧」→ **gate_rejected 事件 id=808228**（gate=1, reason=counterfactual_missing, turn=6），lessons 仍 297 不增 ✓（A12）
  - **活体验证抓到的 bug**：数据库 CHECK 约束  缺 gate_rejected → 门链正确 drop 但事件写库 CheckViolation（Python _VALID_EVENT_TYPES 已加但 DB 约束没同步）。已修 migrations.py（幂等判断加 gate_rejected）+ schema.sql + 手动应用迁移 → 重发后落库成功
  - 注：WS 客户端收 final 即断开会触发 user_message handling failed 日志（send_json 失败），属测试客户端行为，非产品 bug

---

### M5：检索注入端（使用严格）

**交付**

| 文件 | 改动 |
|---|---|
| `tools/builtins/search_lessons.py` | 召回后对每步 `tool` 做 `resolve()`；未解析步骤输出「当前不可用（未装配 X）」+ 日志留痕 |
| 同上 | 召回时机：任务开始时用 `vec_coarse` 宽召回（宁多勿漏） |

**关键约束**：**不得静默降级**——用户/模型必须看到"这条经验的第 3 步现在跑不了"

**验收**：A8
**依赖**：M1（ref 解析），可与 M3/M4 并行

**M5 完成记录（2026-12-15）**：
- search_lessons.py：format_lessons(lessons, mode, *, resolver=None) 加使用侧严格解析——每步 tool ref
  经 CapabilityRegistry.resolve → 未解析显式标注「⚠️当前不可用（code）」+ logger.warning 留痕
  (lessons_unresolved_steps)；resolver 构造失败退化为「unverified」标注（不静默）
- handler 改用合并配置（load_config_with_overrides(conn)）构造 registry（错误: 原读 load_config() 不含 runtime MCP servers）
- 测试 tests/test_m5_usage_strict.py 9 passed
- **存量真实验证**：153 条（752 tool 步）→ 127 处未解析：mcp_unconfigured 39（旧 server 名）、mcp_unverified 88（独立脚本无 live 缓存，PA 运行时读 MCPToolManager._tools_cache）
- **真实 handler 路径**：query「查询持仓股票行情并计算盈亏」→ 输出含 ⚠️当前不可用（mcp_unconfigured）与（mcp_unverified），err=None
- **未做**：vec_coarse 任务开始自动宽召回（计划第二项；context_manager._inject_lessons 是会话启动注入且只输出 lesson_content 单句，无 user_message 挂点，需独立设计）

---

### M6：importance 派生 — ✅ 已完成 2026-12-15

**交付**：`skills/importance.py`（或 `evolution_repo` 内）：公式实现 + 写入/合并时重算。
`use_count` 仍为 0（P2 才产生），本轮只跑通公式与类型权重。

**验收**：`correction`(1.0) > `failure`(0.8) > `success`(0.4) 的排序可复现
**依赖**：M2
**可延后**：不阻塞主链路，建议放到 M4 之后

**完成记录（2026-12-15）**：
- `private_agent/skills/importance.py`：`TYPE_WEIGHTS` / `type_weight` / `usage_score` /
  `corroboration` / `recency` / `compute_importance`（4 位小数、0–1 钳制、naive/aware 容错）
- 写入侧 `_persist_gated_lesson` 改 `compute_importance(lesson_type=result.lesson_type)`（不再用 result.importance）；
  reflection prompt 去掉 importance 自评行（3→1，剩 parse 兜底）
- `apply_merge` 重算 importance（fetch lesson_type/use_count/last_used_at；sample_count++ → corroboration 升）
- 测试 `tests/test_m6_importance.py` **18 passed**；M1–M6 合计 **218 passed**
- **存量回填** `scripts/migrate_2026_12_15_importance.py`：153 条全降（旧 mean 0.641 → 新 mean 0.350；
  distribution success 0.32×126 / correction 0.50×19 / failure 0.44×7 / 0.59×1）

---

### M7：验收测试 A1–A14 — ✅ 已完成 2026-12-15

**交付**：`tests/test_capability_*.py`，每条断言至少一个可执行测试。

**环境注意**：全量 pytest 必须 PA 停机跑；跑前删 `.pytest-tmp` 并加 `--basetemp`（safe-delete shim）。

**依赖**：M0–M6

**完成记录（2026-12-15）**：
- `tests/test_acceptance_capability.py`：A1–A14 每条一个（组）测试 **17 passed**；M1–M7 合计 **235 passed**
- A6 告警实现：`evolution_tools.other_family_alert(total, gated)`（>30%）+ `_lessons_stats_handler` 输出告警行 + `logger.warning("family_vocab_degraded ...")`
- 生产库只读验证 `logs/_m7_verify.py`：A13 存量(id≤296)=**295**；A1 M4 后新写入 5 条 procedure 空=**0**；
  A2 gate_rejected 1 条（gate 1 / counterfactual_missing，样本尚少）；A4 divergence_of 非空 0（SQL 就绪）；
  **A6 other 2 条过门二 1 条 → 50% ⚠️ 告警触发**（小样本，提示词表待复核）；A9 tool refs 766 非法 0（100%）
- **M5 活体验证补记（11:20）**：`search_lessons` 不在任何 skill.yaml 的 dependencies.tools → 模型看不到；
  已给 office/data_analysis/frontend_design 三个 skill.yaml 加 `search_lessons`（safe）。
  旧会话 frozen_hash 变更按 main.py:2107 自动 rebuild（无人工）；重建后 WS 实测 `search_lessons` 被调用，
  输出含 `⚠️当前不可用（mcp_unconfigured）`（旧 server hexin-ifind-ds-quote），err=None（A8 ✓）

---

## 3. 断言 → 阶段映射

| 断言 | 内容 | 落地阶段 |
|---|---|---|
| A1 | 门二无漏放（新写入 procedure 空 = 0） | M3 实现，M4 生效，M7 验 |
| A2 | 门一拒绝率 > 30% | M3/M4（需观察真实写入分布） |
| A3 | 门二拦幻觉工具 + 留痕 | M1 + M3 |
| A4 | 分歧可查询 | M3（SQL 已具备） |
| A5 | 合并生效（sample_count 递增） | M3 + M4 |
| A6 | `other` 中过门二比例 > 30% → 词表失效告警 | M3（需实现告警） |
| A7 | iFinD 全禁用时 MCP 经验可写入 | M1（宽松写入） |
| A8 | 未解析必须告警 | M5 |
| A9 | ref 语法收敛（裸工具名 = 0） | M1 + M3 |
| A10 | 指纹稳定（server 增删不变） | M1 + M2 |
| A11 | 收紧档生效（0.88–0.92 不合并） | M3 |
| A12 | 咨询类不落库 | M3 + M4 |
| A13 | 存量守恒 295 | **M0** |
| A14 | legacy 不污染 canonical | M3 |

---

## 4. 关键决策与风险

| # | 问题 | 判断 |
|---|---|---|
| 1 | 门一要 LLM 调用，成本与延迟 | 每次**沉淀尝试**一次（非每次对话）。加 15s 超时；超时即丢弃该次沉淀。若实测成本高，改批量（会话结束统一判） |
| 2 | family 判定 LLM 调用 | 已有缓存思路；按 `task_summary` 哈希缓存，避免重复判定 |
| 3 | 热路径性能 | 门三是向量检索（ANN，<50ms）；门一 LLM 是主要延迟。**必须异步化或带超时**，不能阻塞流式输出 |
| 4 | 门失败阻断对话 | **最严重的风险**。整段 try/except，任何异常 → 不沉淀 + 日志，绝不冒泡 |
| 5 | M0-4 改 `system_prompt` | 需单独批准；4 条医疗安全项必须保留；须核算长度 |
| 6 | 门二的"已装配校验"依赖实时 `tools/list` | 加 TTL 缓存（如 60s），避免每次写入都打 MCP |
| 7 | 119 legacy 的 family 从哪来 | 用 `_family_llm.json`（295 条全量判定已存在），不重新跑 |
| 8 | **MCP server id 与配置不一致** | 实测 iFinD 为 `hexin-ifind-ds-stock-mcp` / `-news-mcp`，与回填时白名单不同。M1 registry 必须动态读配置（见 M2「已知事实偏差」）；已入库的旧 ref 由 A8 告警承接 |

---

## 5. 建议实施顺序与里程碑

| 里程碑 | 内容 | 可观测成果 |
|---|---|---|
| **MS1** | M0 存量处置收尾 | A13 达标：295 = 146+119+12+15+3，数据面冻结 |
| **MS2** | M1 + M2 | 能对任意任务算出完整 `TaskSignature`，指纹稳定 |
| **MS3** | M3 + M4 | **首个可运行闭环**：新任务结束 → 过三门 → 入库/合并/分歧/丢弃，且不阻断对话 |
| **MS4** | M5 | 召回时未装配步骤显式告警（iFinD 场景可见） |
| **MS5** | M6 + M7 | 全量断言通过 |

**我的倾向**：先做 MS1（M0）。理由——它零依赖、1 次批量 UPDATE + 1 次 prompt 变更即可完成，做完后 A13 立即达标，且后续开发面对的是"已定型的数据"。若反过来先写代码，会出现"代码按 295 条设计、数据却还在变"的返工。

---

## 6. 需要你批准的三件事

| # | 事项 | 影响 |
|---|---|---|
| 1 | M0-4 修改 `system_prompt`（15 条转常驻） | 触及 harness，需你确认篇幅与内容取舍 |
| 2 | M0 全套批量 UPDATE（149 family + 119 legacy + 12/15/3 归档） | 数据面不可逆（有备份表，可回滚） |
| 3 | M4 在 `react_loop.py` 热路径插桩 | 最核心的对话循环，需保证零阻断 |

批准后我按 MS1 → MS5 推进，每个里程碑完成即汇报实测数据，不跨阶段合并提交。
