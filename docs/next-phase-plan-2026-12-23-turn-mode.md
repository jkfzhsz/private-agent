# 对话形态闸门（Turn Mode Gate）设计

- 状态：**已确认**（三态 / lookup 兜底 / 产物默认关闭 蒋先生 2026-12-23 10:19 确认；`artifact_allowed` 独立布尔位 10:39 确认）
- 日期：2026-12-23
- 适用范围：后端会话主链路（`main.py::_handle_user_message` → `core/react_loop.py`），不涉及前端、不涉及工具选择器、不改 system prompt。

---

## 0. 背景与取证

**问题**：简单提问也走完整任务形态——多步推理 + 生成报告产物，工作区产物堆积。

**已核实的结构性事实**：

| 事实 | 证据 |
|---|---|
| 链路无「本轮形态」概念 | 用户消息在 `main.py::_handle_user_message` 直接构造 `ReactLoop` 并 `run_turn`；全仓无复杂度/形态分类器 |
| 预算固定 | `config.yaml models.limits.max_turns: 8`；`ReactLoop.__init__` 取 provider 级 `max_turns` 或该值；按轮新建 / auto_execute 多轮复用同一实例 |
| 提示词默认「交付」 | 基础 system prompt 常驻注入 `config/prompt_segments/delivery_and_safety.md`「收尾四要素」：第一条要求汇报**产出物的绝对路径与关键规格** |
| 承接轮同样重跑 | 近 3 日 `react_events`（session 33114）：用户消息「好的」→ 11 次 `tool_call` / 307 条 `thinking`；「现在跑」→ 10 / 212；「可以，跑面板回归」→ 12 / 153 |
| 产物堆积 | `D:\PA\zizhan\outputs` 12-21～12-22 两天内 18 个 `AH溢价_预回归*` 的 md+docx，含多份一页纸级别重复迭代 |
| 推理深度无代码控制 | 全仓无 `reasoning_effort` / thinking budget 透传（grep 仅命中事件类型名），模型内部 CoT 长度当前不可由 PA 约束 |

**诚实声明**：抽查到的近 3 日会话主要是子瞻的 AH 研究长会话，未抽到纯闲聊样本。上述「简单问题也重推理」不做日志量化断言，但「无形态判定 + 提示词默认交付 + 预算统一 8 轮」成立。

**设计红线（来自 2026-11-01 教训）**：工具可见性不得作为形态判定的代价。锚点分层让 17 个工具不可见 → 模型手搓 urllib → 死循环。本设计**只控预算、产物权限、提示词**，**不隐藏任何工具**。

---

## 1. 目标 / 非目标

### 目标
1. 每轮用户消息判定为 `chat` / `lookup` / `deliver` 三态之一，并输出独立的 `artifact_allowed` 布尔位。
2. 三态决定**迭代预算**与**输出形态提示**；`artifact_allowed` 决定**是否允许写入工作区产物**，默认 `False`。
3. 判定不可靠时有确定性兜底，误判可恢复、可观测、可回滚。

### 非目标（本设计不做）
- 不改工具选择器、`never_include`、锚点、工具 schema 注入集合。
- 不改 system prompt 及 frozen zone（避免 frozen_hash 失效与前缀缓存破坏）。
- 不改记忆/知识库自动检索链路。
- 不改前端（P0 不推送新事件到 WS）。
- 不改模型路由链；不改变 `max_turns` 全局配置语义。
- P0/P1 不做推理强度控制（P2 单列）。

---

## 2. 概念模型：两个独立维度

```text
turn_mode ∈ { chat, lookup, deliver }      # 决定预算与回答形态
artifact_allowed ∈ { True, False }         # 决定是否允许落盘产物，默认 False
```

**为什么拆成两个维度**（对初版三态表的细化，已获「产物默认关闭」授权）：
- 「帮我研究对比 A 和 B」需要多步深挖（`deliver`，8 轮），但用户没要文件 → `artifact_allowed=False`，结论直接写在回复里。
- 「把上面结论整理成报告」→ `deliver` + `artifact_allowed=True`。
- 如果产物权限直接绑定 `deliver`，任何被分类为深度的提问都会重新自动产出报告，问题原样复发。

### 2.1 三态语义

| | chat（直答） | lookup（轻操作） | deliver（交付） |
|---|---|---|---|
| 典型触发 | 概念、观点、寒暄、单点常识 | 查数、读文件、算一下、小修改、单点追问 | 多步研究、代码工程、明确交付请求 |
| 工具 | 全量可见，按需；鼓励零工具 | 全量可见，按需 | 全量可见 |
| 迭代预算上限 | 2 | 4 | 8（现状） |
| 输出形态 | 自然段，不套报告模板，建议 ≤300 字 | 结论 + 必要证据，可用表 | 报告模板 / 收尾四要素 |
| 产物权限 | 由 `artifact_allowed` 决定（默认 False） | 同左 | 同左 |

### 2.2 `artifact_allowed` 判定
只有以下来源可以令其为 `True`：
1. 显式交付表达（规则命中，见 §3.2）；
2. 分类器判断用户明确要求持久文件（P1，需 `confidence ≥ 0.6`）；
3. 会话豁免：`session_kind ∈ {room, monitor}` 或 `room_meta` 非空（会议室/无涯开发会话，产物是正常输出）；
4. 承接继承：上一轮 `artifact_allowed=True` 且本轮是承接短句。

其余一律 `False`。

---

## 3. 判定链

判定发生在 `main.py::_handle_user_message`，构造 `ReactLoop` **之前**（同一会话锁内，`cfg`/`conn`/`session_id`/`content`/`session_kind`/`room_meta` 均已就绪）。纯函数便于单测。

### 3.0 输入
- `content`：原始用户消息文本（hook 修改前；hook 改写场景见 §7 边界）
- `session_kind`、`room_meta`
- 附件标记：正文含 `[用户粘贴图片:` 或 `[已上传文件:`（`react_loop._messages_contain_image` 同款判据）
- `prev`：本会话最近一条 `turn_mode` 事件（`order by id desc limit 1`）；`resume=True` 时取中断轮那一 turn 的事件
- `resume: bool`

> 状态不存内存：重启后仍能从 `react_events` 恢复继承语境。无历史 → `prev=None`。

### 3.1 顺序（先命中先定）

1. **豁免**：`session_kind ∈ {room, monitor}` 或 `room_meta` 非空 → `deliver + True`，`source=exempt`。
2. **resume**：`resume=True` 且中断轮有 `turn_mode` 事件 → 原样复用，`source=resume`；无事件 → `deliver + True`（断点续跑属于任务）。
3. **否定表达**：命中否定词（`直接说 / 直说 / 直接回答 / 别写文件 / 不要写文件 / 不用生成 / 不用落盘 / 别出报告 / 口头说`）→ `artifact_allowed=False`，`source=rule_negation`；**不终止**，继续走 4-6 决定 mode。
4. **显式交付**：命中「交付动词 + 文件名词」组合（生成/导出/保存/写入/写到/写成/整理成/输出为/转成/做成/出一份/写一份 + 报告/文档/文件/表格/PPT/Word/Excel/HTML/PDF/CSV/图/清单/脚本/代码文件等）→ `deliver + True`，`source=rule_explicit`。
5. **承接继承**：去掉标点后 ≤8 字且整体匹配确认/继续集合（好的/好/可以/行/继续/开始/现在跑/现在做/现在执行/动手/跑吧/做吧/来吧/嗯 等）且 `prev` 存在 → 继承 `prev.turn_mode` 与 `prev.artifact_allowed`，`source=inherit`。**先于寒暄判定**：「好的」在有任务的会话里是继续，不是寒暄；只有 `prev` 不存在时才落到寒暄 → chat。
6. **寒暄/纯应答**：整句 ≤12 字且整体匹配问候/感谢集合（你好/在吗/谢谢/收到/明白/嗯 等，不含任务词）→ `chat + False`，`source=rule_greeting`。
7. **分类器**（P1 启用）：输入 `content`、`prev` 摘要、`has_attachment`；输出严格 JSON：
   ```json
   {"mode": "chat|lookup|deliver", "artifact_allowed": false, "confidence": 0.0, "reason": "≤15字"}
   ```
   `confidence < 0.6`、解析失败、超时（2.0s）、适配器不可用 → 落入 8。`source=classifier`。
8. **兜底**：`lookup + False`，`source=fallback_low_conf | fallback_error`。

规则语义说明：
- 形态判定词表放 `core/turn_mode.py` 常量（不是 config），由单测锁死；别名收紧原则同工具别名（避免「好的」「整理」这类宽词误命中）。
- 否定（3）只关产物门，与模式解耦；「分析一下但别写文件」仍可进入 `deliver` 深度（但若终态 mode 由分类器给出的 deliver，`artifact_allowed` 仍强制 False）。
- 附件不改变形态：图片问「这是什么」可为 chat；「把上传的 xlsx 转成 csv」被 4 捕获。

### 3.2 分类器规格（P1）
- **模型**：`fallback_chain` 首个非视觉/非推理优先的轻模型（默认取链首；`config` 可指 provider）；`temperature=0`，`max_tokens ≤ 200`，不带工具。
- **提示词**：≤ 800 token；含判定口径（§2.1 表格）、`artifact_allowed` 口径（"用户明确要文件/导出/保存才 true，否则 false"）、8–12 条 few-shot（从真实日志标注集抽取）；要求只输出 JSON。
- **解析**：剥离代码围栏 → `json.loads` → 枚举校验 + `isinstance` 防御（沿用全仓约定）。
- **延迟与成本**：只对真正的歧义走这一次调用；目标 P95 < 1.5s；超时立即兜底。
- **影子模式**：`classifier.shadow=true` 时照常计算并记录 `turn_mode` 事件（`shadow: true`），**不生效**——生效值仍走 P0 规则结果；对照若干天后翻 `enforce`。

---

## 4. 执行约束

### 4.1 迭代预算
- 当轮有效上限：`min(provider_max_turns 或 config max_turns, mode_budget[mode])`。
- 实现：`ReactLoop.__init__(..., turn_mode: TurnModeDecision | None = None)`；`__init__` 把服务商/全局上限存为 `_base_max_iterations`；每个 `run_turn` 起始处按 decision 计算 `self._max_iterations = min(_base_max_iterations, resolve_budget(cfg, mode))`（`None` 决策时不改，旧行为零回归）。「继续」扩展仍直接加在 `_max_iterations` 上，轮内语义不变。
- `auto_execute` 多轮：一个 `_handle_user_message` 调用只判定一次，所有 round 复用同一 decision。
- 非 deliver 轮触发上限询问（`_ask_continue_or_stop`）时：P0 沿用现状（罕见，出现即记入观测指标）；P1 改为**收尾指令**（提示模型基于已有信息直接作答）而非弹继续/停止对话。

### 4.2 每轮模式块（不改 system prompt）
- 位置：`run_turn` 第 1 次迭代、`status_bar` 注入块之后，向 `messages` 末尾追加一条**仅内存、不落 messages 表**的 `role=user` meta 消息。与状态栏同款，位于上下文末尾，不破坏 KV 前缀。
- 审计：写一条 `context_injected` 事件，`payload.source="turn_mode"`、`preview`、`bytes`。
- 草稿文本（实现可微调措辞，语义不变）：

```text
[本轮形态：直答]
本轮按简单对话处理：直接作答，不创建任何文件/报告/产物，不展开多步研究；工具仅在某一步确有必要时使用。不套报告模板，尽量控制在 300 字内。如判断用户实际需要完整交付，先给结论，再用一句提问确认是否需要产出文件。

[本轮形态：轻操作]
本轮为单点查询/操作：可用工具，但只做得到结果所必需的步骤；结果与必要证据直接写在回复中，不创建文件/报告。若确需落盘，先向用户说明并等待确认。

[本轮形态：交付（不落盘）]
本轮允许多步处理与工具调用；但用户未要求文件产出——结论直接写在回复中，不要调用 file_write / render_preview / ws_write / ws_rm。确需文件时先询问用户。

[本轮形态：交付（可落盘）]
按完整任务执行；确有产出物时在收尾一次性给出绝对路径与关键规格（基础规范中的「收尾四要素」仅在有产出物时适用）。
```

- 注入**仅第 1 迭代**；后续迭代若模型碰了产物工具，由门控回传的 guidance 兜底提醒。

### 4.3 产物门（硬闸）
- **门控集合**（常量 `ARTIFACT_TOOLS`）：`file_write`、`render_preview`、`ws_write`、`ws_rm`。
- **位置**：`react_loop.py` 工具分发段，`tool_def = self._find_tool(tool_name)` 之后、`pre_tool_use` hook 与权限确认之前。
- **条件**：`self._turn_artifact_allowed is False and tool_name in ARTIFACT_TOOLS`。
- **行为**：不执行工具，回传 `tool_result`（`error` + `output` 留空）并在 `output` 中给 guidance；同时写 `turn_mode_gate_rejected` 事件。不中断循环，模型据 guidance 在对话内作答或向用户确认：

```text
本轮为{直答|轻操作}形态，不创建文件产物。请直接在对话中给出结果。
若确需产出文件，请在回复中说明需要生成什么文件，并只给出一个明确选项等用户确认；用户确认后本轮可转为交付。
```

- **`code_execution` 不在硬闸内**：它同时承担计算/取数；非交付轮在模式块中引导其只写 `.sandbox/{session_id}`（临时目录，不算产物）。通过 P1 指标「非交付轮工作区新增产物数」度量泄漏，不为堵它牺牲计算能力。
- 不改变工具 schema 注入——工具依然全部可见可调，只是落盘类被拒。

### 4.4 收尾规范联动
`delivery_and_safety.md` 的「收尾四要素」只在**确有产出物**时适用；非交付轮由模式块显式声明不适用（见 §4.2 文本），不需要改常驻文档本身。

---

## 5. 数据与可观测

### 5.1 新增事件类型（`react_events`）

| event_type | payload | 落库 |
|---|---|---|
| `turn_mode` | `{mode, artifact_allowed, source, prev_mode, prev_artifact_allowed, confidence, reason, classifier_ms, shadow, budget}` | 每轮 1 条；直接 `insert_react_event`，**不推 WS** |
| `turn_mode_gate_rejected` | `{tool_name, mode, artifact_allowed: false}` | 每次拦截 1 条；不推 WS |

**必须同步改三处**（否则 insert 抛 `ValueError` 或被 DB CHECK 拒绝）：
1. `storage/react_events.py::_VALID_EVENT_TYPES` 增加 `turn_mode`、`turn_mode_gate_rejected`；
2. `storage/migrations.py` 的 `react_events_event_type_check` 迁移分支：判重条件加两个类型，`ADD CONSTRAINT` 列表补上（幂等，沿用现状写法）；
3. `storage/schema.sql` 的 `event_type` CHECK 定义同步。

**无需新增迁移**：继承状态从 `react_events` 读取最后一条 `turn_mode`（走现有 `(session_id, id)` 索引路径）。

### 5.2 指标（上线后从事件统计）
- 三态分布、各 `source` 占比（规则/继承/分类器/兜底）。
- 误判交付漏判信号：非交付轮之后同会话下一条用户消息命中 `rule_explicit` 的比例（"用户不得不补一句要文件"）。
- 门控拦截次数与拦截工具分布。
- 非交付轮产物泄漏：工作区（排除 `.sandbox/`、`archive/ctx-*`）新增文件数 > 0 轮次（P1 在轮末做一次目录快照比对，结果写回 `turn_mode` 事件计数或独立字段）。
- 预算触顶（非 deliver 轮出现 `iteration_limit_reached` / 继续询问）次数。
- 直答轮 `thinking` 事件数、`tool_call` 数、耗时（对比基线：近 3 日 353 tool_call / 26 final）。

---

## 6. 边界用例

| 输入 | 期望判定 | 说明 |
|---|---|---|
| 「今天周几」 | chat / False | datetime 仍可调（工具不隐藏） |
| 「解释一下久期」 | chat / False | 不套报告模板 |
| 「查一下茅台今天股价」 | lookup / False | 工具按需，答案在对话 |
| 「帮我研究 AH 溢价为什么不收敛」 | deliver / False | 深度允许，默认不落盘 |
| 「把上面结论整理成报告」 | deliver / True | rule_explicit |
| 「好的」（上一轮 deliver+True） | deliver / True | 承接继承 |
| 「好的」（上一轮 chat） | chat / False | 承接继承，不可一律判 deliver |
| 「继续」（上一轮 lookup） | lookup / False | 同上 |
| 「好的，出一页总结」 | 分类器：deliver，artifact 依是否要文件 | 非纯承接短句 |
| 上传图片「这是什么」 | chat 或 lookup / False | 附件不强行升级 |
| 「直接说，别写文件」 | 任意 mode / False | rule_negation 强制关产物 |
| 会议室会话 | deliver / True | exempt |
| 无涯 monitor 会话 | deliver / True | exempt |
| 断点恢复（resume） | 复用中断轮判定 | 无记录则 deliver / True |
| hook 改写用户输入 | P0 以改写前文本判定 | 改写幅度大时 P1 复跑规则（低成本） |

---

## 7. 分阶段实施

### P0（规则 + 预算 + 模式块 + 产物门）
新增/改动文件：

| 文件 | 改动 |
|---|---|
| `backend/private_agent/core/turn_mode.py`（新） | 枚举常量、`TurnModeDecision` dataclass、`prefilter_*` / `resolve_turn_mode()`（纯函数 + DB 读 prev）、`render_mode_block()`、`ARTIFACT_TOOLS`、预算表、规则词表 |
| `backend/private_agent/main.py` | `_handle_user_message` 构造 `ReactLoop` 前调用判定并传入 |
| `backend/private_agent/core/react_loop.py` | 接收 `turn_mode`；当轮预算；第 1 迭代注入模式块 + `context_injected` 审计；`_find_tool` 后产物门 + `turn_mode_gate_rejected`；每轮开始写 `turn_mode` 事件 |
| `backend/config/config.yaml` | `context.turn_mode` 配置块（见下） |
| `backend/private_agent/storage/react_events.py` / `migrations.py` / `schema.sql` | 事件白名单与 CHECK |
| `backend/tests/test_turn_mode.py`（新） | 规则/继承/否定/兜底/解析 |
| `backend/tests/test_react_loop_turn_mode.py`（新） | 预算覆盖、模式块注入与审计、门控拒绝且工具集合不变、deliver 现状等价 |

配置草稿：
```yaml
context:
  turn_mode:
    enabled: true                # 回滚开关：false = 完全旧行为
    classifier:
      enabled: false             # P1 打开
      shadow: true               # P1 影子期
      model: ""                  # 空 = fallback_chain 首个可用文本模型
      timeout_sec: 2.0
      confidence_min: 0.6
    budgets:
      chat: 2
      lookup: 4
      deliver: 8
```

P0 验收：
1. 上述单测全绿；既有相关测试不回归（不跑全量 pytest，按文件跑；全量需 PA 停机）。
2. 离线回放近 2 周真实用户消息，输出三态分布与规则命中率，人工抽查误判；不落库。
3. 重启 PA 后走真实链路验证：简单提问 → `turn_mode` 事件为 chat、`tool_call=0`、工作区零新增文件；明确要报告 → deliver+True 正常产出；承接短句 → 继承前轮模式。证据 = `react_events` 查询 + 工作区文件时间戳。

### P1（分类器 + 度量）
1. 标注集：从真实日志抽 80–120 条消息，AI 预标 + 蒋先生抽查确认 chat/lookup/deliver + artifact；放 `backend/eval/` 下脚本可跑，测准确率/混淆矩阵。
2. 影子模式跑 3–5 天：对照 `turn_mode` 事件（`shadow=true`）与真实用户后续行为；达标后 `enforce`。
3. 轮末产物泄漏比对（§5.2）与误判漏判指标看板（SQL 即可，不新建页面）。
4. 非 deliver 轮预算触顶改收尾指令（§4.1）。
5. 回滚开关：`enabled: false` 立即回到旧行为；`classifier.enabled: false` 仅退回规则层。

### P2（推理强度）
- 核实 DeepSeek / Step 适配层是否支持 `reasoning_effort` 或等价参数（需实际接口验证，不预设）；支持则在 provider 适配层透传：chat 用最低档，deliver 用默认档。
- 不支持则本项关闭，仅以预算/提示块约束，不承诺 CoT 压缩。
- 可选：场景级默认偏置（如清和偏 chat、子瞻偏 lookup）由配置给出，仍需过规则与分类器。

---

## 8. 风险与回滚

| 风险 | 缓解 |
|---|---|
| 任务误判为 chat/lookup，用户被迫补一句 | 显式交付规则优先、承接继承、模式块要求模型主动询问单一选项；指标跟踪「非交付轮后紧接 rule_explicit 比例」 |
| 分类器延迟/不可用 | 只对歧义调用；2s 超时；失败兜底 lookup；影子期先量准确率 |
| 模式块被长上下文稀释 | 产物门硬拦截兜底；拦截计数可观测；必要时后续迭代重复注入 |
| `code_execution` 绕过产物门写文件 | 不硬拦（计算依赖）；模式块引导写 `.sandbox`；P1 度量泄漏率，必要时再评估更严格手段 |
| 事件类型被 CHECK 拒绝 | §5.1 三处同步 + 迁移幂等；持久化失败仅告警不阻断轮次（审计写入 try/except） |
| frozen_hash 被破坏 | 不改 system prompt；模式块与状态栏同款瞬时注入 |
| auto_execute 多轮 / resume 丢失状态 | 判定按 `_handle_user_message` 一次、round 复用；resume 读中断轮 `turn_mode` 事件 |
| 回滚 | `context.turn_mode.enabled: false` → 判定不生效、门控不拦、预算用原值 |

---

## 9. 测试计划

- `test_turn_mode.py`：规则词表命中/不命中（含易误命中反例，如「同步一下」「把这个删掉」不得命中交付）；承接继承需 prev；否定强制 False 但模式继续；resume 复用；豁免会话；分类器解析（非法 JSON / 围栏 / 枚举错 / 低置信 / 抛错 → 兜底 lookup+False）；`render_mode_block` 四段文本与预期约束一一对应。
- `test_react_loop_turn_mode.py`：chat/lookup 预算分别生效且 deliver 与现状一致；第 1 迭代恰好注入一次模式块且写 `context_injected(source=turn_mode)`；`artifact_allowed=False` 时 `file_write`/`render_preview`/`ws_write`/`ws_rm` 被拒并回传 guidance、`turn_mode_gate_rejected` 落库、模型可继续产出最终答案；`artifact_allowed=True` 时不拦；工具 schema 列表与 baseline 完全一致（工具可见性不变）；`turn_mode` 事件每轮一条。
- 跑法：按文件跑（`PYTHONPATH` 需 unset；basetemp 指到 D 盘；Git Bash 下不要传 nodeid）。全量回归仅 PA 停机时跑。
