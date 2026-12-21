"""三条硬门 —— 门三：新颖性门 + 三分类（spec §2.3 / §2.4）。

三条硬门（§2）：门一 反事实门（LLM + 四校验）、门二 可执行门（纯代码六校验）、
**门三 新颖性门（纯代码，本模块当前实现的部分）**。

## 门三（§2.3）

在 `family` + `scope(scene)` 相同的候选集内取 top-3（向量检索，`cos` 降序），
按 §2.4 三分类处理。**纯代码，不经 LLM**。

- 候选 `vec_model` 不一致或无向量 → 降级为纯 `tool_fingerprint` 判定。
- **不做单点阈值判定**，一律按 §2.4 双阈值。

## 三分类（§2.4）

前置定义::

    具区分性(e) := e.procedure 中存在至少一步 tool，且该 tool ≠ tool:builtin:code_execution

| 分类 | 条件 | 动作 |
|---|---|---|
| 重复 merge | fp 相等 ∧ cos ≥ 0.88 ∧ 双方具区分性 | 不新增；sample_count++；procedure 取更详细者 |
| 重复 merge（收紧） | fp 相等 ∧ cos ≥ 0.92 ∧ 任一方不具区分性 | 同上 |
| 分歧 divergence | fp 不等 ∧ cos ≥ 0.85 | 新增，标 divergence_of = e.id |
| 新颖 new | 其余 | 新增 |

**双阈值方向**：merge 误判不可恢复 → 严（0.88 / 0.92）；divergence 误判只是多一条待查 → 宽（0.85）。

**A14**：`legacy=true` 的记录不得作 merge 目标 / divergence 基准 → 候选查询一律
`AND NOT legacy`。
"""
from __future__ import annotations

import difflib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from private_agent.core.capability_ref import CapabilityRefError, parse_ref

logger = logging.getLogger(__name__)

__all__ = [
    "GateResult",
    "MIN_ACTION_LEN",
    "MIN_EXEC_RATIO",
    "gate_executability",
    "Counterfactual",
    "counterfactual_similarity",
    "validate_counterfactual",
    "generate_counterfactual",
    "gate_counterfactual",
    "MERGE_THRESHOLD",
    "MERGE_THRESHOLD_TIGHT",
    "DIVERGENCE_THRESHOLD",
    "Candidate",
    "NoveltyDecision",
    "is_discriminating",
    "three_way_classify",
    "fingerprint_only_classify",
    "gate_novelty",
    "apply_merge",
]

# ── 阈值（§2.4 双阈值）────────────────────────────────────────────────────
MERGE_THRESHOLD = 0.88        # 双方具区分性
MERGE_THRESHOLD_TIGHT = 0.92  # 任一方不具区分性（指纹无信息 → 更严）
DIVERGENCE_THRESHOLD = 0.85   # 指纹不等 → 宽

CODE_EXECUTION_REF = "tool:builtin:code_execution"


@dataclass(frozen=True)
class Candidate:
    """同 family+scene 的已有经验（候选）。"""

    id: int
    tool_fingerprint: str | None
    procedure: list = field(default_factory=list)
    cos: float | None = None
    legacy: bool = False


@dataclass(frozen=True)
class NoveltyDecision:
    """门三判定结果。"""

    action: Literal["new", "merge", "divergence"]
    target_id: int | None = None
    cos: float | None = None
    threshold: float | None = None
    tightened: bool = False
    reason: str = ""

    @property
    def is_merge(self) -> bool:
        return self.action == "merge"

    @property
    def is_divergence(self) -> bool:
        return self.action == "divergence"


def _load_procedure(proc: Any) -> list:
    """JSONB 读回来可能是 str（asyncpg 老坑）。"""
    if isinstance(proc, str):
        try:
            proc = json.loads(proc)
        except Exception:  # noqa: BLE001
            return []
    return proc if isinstance(proc, list) else []


def is_discriminating(procedure: Any) -> bool:
    """具区分性（§2.4）：存在至少一步 tool，且 tool ≠ tool:builtin:code_execution。

    全部只用 code_execution 的经验，其指纹恒等 → 指纹相等不提供判别信息，
    不能再按 0.88 合并，必须走 0.92 收紧档。
    """
    proc = _load_procedure(procedure)
    for step in proc:
        if not isinstance(step, dict):
            continue
        ref = str(step.get("tool") or "").strip()
        if ref and ref != CODE_EXECUTION_REF:
            return True
    return False


def _detail_size(procedure: Any) -> int:
    proc = _load_procedure(procedure)
    try:
        return len(json.dumps(proc, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        return 0


def three_way_classify(
    *,
    fingerprint: str | None,
    procedure: Any,
    candidates: list[Candidate],
) -> NoveltyDecision:
    """三分类（§2.4）—— 纯函数，按候选顺序（cos 降序）判定。

    Args:
        fingerprint: 新经验的 `tool_fingerprint`（可为 None）。
        procedure: 新经验的 procedure（list 或 JSONB 字符串）。
        candidates: 同 family+scene 候选，`cos` 降序（`cos=None` 的跳过）。

    Returns:
        `NoveltyDecision`：`merge`（带 target/threshold/tightened）/
        `divergence`（带 target）/ `new`。
    """
    new_disc = is_discriminating(procedure)
    new_fp = fingerprint or None
    for c in candidates:
        if c.cos is None:
            continue
        cand_fp = c.tool_fingerprint or None
        if new_fp is None and cand_fp is None:
            # 双方都无指纹：无信息，既不判 merge 也不判 divergence
            continue
        same_fp = new_fp is not None and new_fp == cand_fp

        if same_fp:
            if new_disc and is_discriminating(c.procedure):
                if c.cos >= MERGE_THRESHOLD:
                    return NoveltyDecision(
                        action="merge", target_id=c.id, cos=c.cos,
                        threshold=MERGE_THRESHOLD, tightened=False,
                        reason="同指纹且双方具区分性，cos≥0.88",
                    )
            else:
                # 任一方不具区分性：指纹无信息 → 收紧到 0.92
                if c.cos >= MERGE_THRESHOLD_TIGHT:
                    return NoveltyDecision(
                        action="merge", target_id=c.id, cos=c.cos,
                        threshold=MERGE_THRESHOLD_TIGHT, tightened=True,
                        reason="指纹无区分度，走收紧档 cos≥0.92",
                    )
                # 0.88–0.92 之间：不得合并（A11）→ 落到 new（fp 相等不满足 divergence）
        else:
            if c.cos >= DIVERGENCE_THRESHOLD:
                return NoveltyDecision(
                    action="divergence", target_id=c.id, cos=c.cos,
                    threshold=DIVERGENCE_THRESHOLD,
                    reason="同族任务指纹不同且 cos≥0.85 → 方法分歧",
                )

    return NoveltyDecision(action="new", reason="无候选满足 merge/divergence 条件")


def fingerprint_only_classify(
    *,
    fingerprint: str | None,
    procedure: Any,
    candidates: list[Candidate],
) -> NoveltyDecision:
    """降级判定（§2.3）：无向量 / vec_model 不一致 → 纯 `tool_fingerprint`。

    保守规则（无 cos 可用，不能区分 0.88/0.92 档）：
    - `fingerprint` 相等 **且双方具区分性** → merge
    - 否则 → new（不具区分性时 fingerprint 恒同，若 merge 会大量误并）

    divergence 需 cos 判定，降级下**不产生 divergence**。
    """
    if not fingerprint:
        return NoveltyDecision(action="new", reason="降级：无指纹，无法判定")
    new_disc = is_discriminating(procedure)
    if not new_disc:
        return NoveltyDecision(
            action="new",
            reason="降级：新经验不具区分性（指纹无判别信息），不合并",
        )
    for c in candidates:
        if c.tool_fingerprint == fingerprint and is_discriminating(c.procedure):
            return NoveltyDecision(
                action="merge", target_id=c.id, cos=None,
                threshold=None, tightened=False,
                reason="降级：指纹相等且双方具区分性（无向量）",
            )
    return NoveltyDecision(action="new", reason="降级：无指纹相等的具区分性候选")


# ── 候选检索（SQL）────────────────────────────────────────────────────────

_SQL_VEC_CANDIDATES = """
    SELECT id, tool_fingerprint, procedure, legacy,
           (1 - (vec <=> $3::text::vector))::float8 AS cos
    FROM skill_lessons
    WHERE is_active
      AND NOT legacy
      AND family = $1
      AND scope = $2
      AND vec IS NOT NULL
      AND vec_model = $4
      AND ($5::bigint IS NULL OR id <> $5)
    ORDER BY vec <=> $3::text::vector
    LIMIT 3
"""

_SQL_FP_CANDIDATES = """
    SELECT id, tool_fingerprint, procedure, legacy, NULL::float8 AS cos
    FROM skill_lessons
    WHERE is_active
      AND NOT legacy
      AND family = $1
      AND scope = $2
      AND tool_fingerprint = $3
      AND tool_fingerprint IS NOT NULL
      AND ($4::bigint IS NULL OR id <> $4)
    ORDER BY sample_count DESC, id ASC
    LIMIT 3
"""


def _vec_literal(vec: Any) -> str:
    """向量 → pgvector 字面量字符串。

    两种输入都要兼容：
    - list[float]（内存计算得到）→ 格式化字面量
    - str（asyncpg 读 `vec` 列返回的就是字符串 `'[...]'` —— 未注册 pgvector codec）
      → 原样返回；不做 list() 否则会得到单个字符 `'['`（实测报
      "could not convert string to float: '['" 并静默降级）
    """
    if isinstance(vec, (str, bytes)):
        s = vec.decode("utf-8") if isinstance(vec, bytes) else vec
        return s.strip()
    return "[" + ",".join(f"{float(x):.6f}" for x in vec) + "]"


async def gate_novelty(
    conn,
    *,
    family: str,
    scene: str,
    vec: Any,
    vec_model: str | None,
    tool_fingerprint: str | None,
    procedure: Any,
    exclude_id: int | None = None,
) -> NoveltyDecision:
    """门三入口：取 top-3 候选 → 三分类（§2.3）。

    vec 为空或 vec_model 为空 / 无同模型候选 → 降级纯指纹判定。

    Args:
        conn: asyncpg 连接。
        family: 任务族（候选集限定）。
        scene: 场景（DB 列 `scope`）。
        vec: 新经验向量（1024 维）。
        vec_model: 向量模型标识。
        tool_fingerprint: 新经验指纹。
        procedure: 新经验 procedure。
        exclude_id: 排除自身（更新场景）。
    """
    vec_ok = bool(vec) and bool(vec_model)
    if vec_ok:
        try:
            rows = await conn.fetch(
                _SQL_VEC_CANDIDATES,
                family, scene, _vec_literal(vec), vec_model, exclude_id,
            )
            cands = [
                Candidate(
                    id=int(r["id"]),
                    tool_fingerprint=r["tool_fingerprint"],
                    procedure=_load_procedure(r["procedure"]),
                    cos=float(r["cos"]) if r["cos"] is not None else None,
                    legacy=bool(r["legacy"]),
                )
                for r in rows
            ]
            if cands:
                return three_way_classify(
                    fingerprint=tool_fingerprint,
                    procedure=procedure,
                    candidates=cands,
                )
        except Exception as e:  # noqa: BLE001 - 向量检索异常 → 降级
            logger.warning("gate_novelty vector query failed, degrade to fp: %s", e)

    # 降级：纯指纹
    try:
        rows = await conn.fetch(
            _SQL_FP_CANDIDATES,
            family, scene, tool_fingerprint, exclude_id,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("gate_novelty fp query failed: %s", e)
        return NoveltyDecision(action="new", reason="候选查询失败，按 new 处理")
    cands = [
        Candidate(
            id=int(r["id"]),
            tool_fingerprint=r["tool_fingerprint"],
            procedure=_load_procedure(r["procedure"]),
            cos=None,
            legacy=bool(r["legacy"]),
        )
        for r in rows
    ]
    return fingerprint_only_classify(
        fingerprint=tool_fingerprint,
        procedure=procedure,
        candidates=cands,
    )


def _col(row, key: str, default=None):
    """安全取列（asyncpg Record / dict 皆可；缺列 → default）。"""
    try:
        v = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v


async def apply_merge(
    conn,
    *,
    target_id: int,
    new_procedure: Any,
) -> dict:
    """执行 merge 动作（§2.4）：`sample_count++`、`procedure` 取更详细者、`importance` 重算。

    `importance` 按 spec §3 派生公式重算（M6）：`sample_count` 增长 → `corroboration` 上升。

    Returns:
        ``{"target_id": int, "sample_count": int, "procedure_updated": bool,
        "importance": float}``
    """
    from private_agent.skills.importance import compute_importance

    row = await conn.fetchrow(
        "SELECT procedure, sample_count, lesson_type, use_count, last_used_at "
        "FROM skill_lessons WHERE id=$1", target_id)
    if row is None:
        raise ValueError(f"merge target 不存在: {target_id}")
    old_proc = _load_procedure(row["procedure"])
    new_proc = _load_procedure(new_procedure)
    more_detail = _detail_size(new_proc) > _detail_size(old_proc)

    new_sample = int(row["sample_count"]) + 1
    new_imp = compute_importance(
        lesson_type=_col(row, "lesson_type", "success"),
        use_count=int(_col(row, "use_count", 0) or 0),
        sample_count=new_sample,
        last_used_at=_col(row, "last_used_at", None),
    )

    if more_detail:
        await conn.execute(
            "UPDATE skill_lessons SET sample_count = $2, procedure = $3::jsonb, "
            "importance = $4, updated_at = now() WHERE id = $1",
            target_id, new_sample, json.dumps(new_proc, ensure_ascii=False), new_imp,
        )
    else:
        await conn.execute(
            "UPDATE skill_lessons SET sample_count = $2, importance = $3, "
            "updated_at = now() WHERE id = $1",
            target_id, new_sample, new_imp,
        )
    return {
        "target_id": target_id,
        "sample_count": new_sample,
        "procedure_updated": more_detail,
        "importance": new_imp,
    }


# ══════════════════════════════════════════════════════════════════════════
# 门二：可执行门（§2.2）—— 纯代码，六条校验全过才通过
# ══════════════════════════════════════════════════════════════════════════

MIN_ACTION_LEN = 8       # 每条 action ≥ 8 字符（拦"处理数据""完成分析"这类占位）
MIN_EXEC_RATIO = 0.60    # 含 tool 或 check 的步骤占比下限（试点新增）


@dataclass(frozen=True)
class GateResult:
    """门一/门二共用的通过/拒绝结果。

    `code`：机读结果码。门二默认 "ok"/""；门一用于 gate_rejected 留痕
    （如 `counterfactual_too_vague` / `counterfactual_no_anchor` / `counterfactual_restate`）。
    """

    passed: bool
    failures: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    code: str = ""

    @property
    def ok(self) -> bool:
        return self.passed

    @classmethod
    def pass_(cls, warnings: list[str] | tuple[str, ...] = (),
              code: str = "ok") -> "GateResult":
        return cls(passed=True, warnings=tuple(warnings), code=code)

    @classmethod
    def fail(cls, failures: list[str] | tuple[str, ...],
             warnings: list[str] | tuple[str, ...] = (),
             code: str = "") -> "GateResult":
        return cls(passed=False, failures=tuple(failures),
                   warnings=tuple(warnings), code=code)


def _has_exec(step: dict) -> bool:
    """该步是否"可执行/可验证"：含 tool 或 check（§2.2 第 5/6 条）。"""
    return bool(str(step.get("tool") or "").strip()) or bool(
        str(step.get("check") or "").strip())


def gate_executability(
    procedure: Any,
    *,
    registry: Any = None,
    local_tool_names: set[str] | None = None,
) -> GateResult:
    """门二（§2.2）：`procedure` 能否落成「工具 + 参数 + 顺序」或「条件 → 动作」。

    **纯代码，不经 LLM。六条全过才通过：**

    1. `len(procedure) >= 1`
    2. 每步 `action` 长度 ≥ 8 字符
    3. 至少一步 `tool` 存在且是合法 capability-ref，并分轨校验：
       - `tool:builtin:<name>` 必须在本地工具注册表（**拦幻觉内置名**）
       - `tool:mcp:<server>/<tool>` 语法 + 若 server 可连（live 有名单）则 `<tool>` 必须在其中；
         未装配仅校验语法（**宽松写入** —— iFinD 曾全禁用时金融经验仍要能写进来）
       - `skill:` / `lesson:` 仅校验语法
    4. 每步 `order` 为整数、连续且从 1 开始
    5. 含 `tool` 或 `check` 的步骤占比 ≥ 60%
    6. 第 1 步（`order==1`）必须含 `tool` 或 `check`

    `args_hint` / `check` 缺失**只告警不拒绝**（信息不全 ≠ 无价值）。

    Args:
        procedure: procedure 列表或 JSONB 字符串（asyncpg 读回）。
        registry: M1 `CapabilityRegistry`（提供内置名单与 MCP live 名单）。
        local_tool_names: 无 registry 时的本地工具名集合（测试/独立调用用；
            None → `collect_local_tool_names()`）。

    Returns:
        `GateResult(passed, failures, warnings)`。
    """
    proc = _load_procedure(procedure)
    failures: list[str] = []
    warnings: list[str] = []

    # 1) 非空
    if not proc:
        return GateResult.fail(["procedure 为空（len < 1）"])

    steps = [s for s in proc if isinstance(s, dict)]
    if len(steps) != len(proc):
        failures.append("procedure 含非对象元素")

    # 1) 同校验 + 4) order 连续从 1 开始
    n = len(steps)
    orders: list[Any] = [s.get("order") for s in steps]
    if not all(isinstance(o, int) and not isinstance(o, bool) for o in orders):
        failures.append(f"order 必须为整数: {orders!r}")
    elif sorted(orders) != list(range(1, n + 1)):
        failures.append(f"order 不连续/不从1开始: {orders!r}（期望 1..{n}）")

    # 2) action 长度 ≥ 8（每步）
    short = [i for i, s in enumerate(steps, 1)
             if len(str(s.get("action") or "").strip()) < MIN_ACTION_LEN]
    if short:
        failures.append(f"第 {short} 步 action 过短（<{MIN_ACTION_LEN} 字符，占位式）")

    # 3) tool 校验（分轨）
    if registry is None:
        if local_tool_names is None:
            from private_agent.core.capability_registry import collect_local_tool_names
            local_tool_names = collect_local_tool_names()
        local = set(local_tool_names)

        def _check_tool(ref):
            if ref.kind == "builtin" and ref.name not in local:
                return f"内置工具不存在: {ref.name}"
            return ""

    else:
        def _check_tool(ref):
            r = registry.resolve(ref)
            if ref.kind == "builtin":
                return "" if r.write_allowed else f"内置工具不存在: {ref.name}"
            if ref.kind == "mcp" and r.code == "mcp_tool_unknown":
                # 仅当 server 可连（live 名单已拿到）才会到这里 → 工具名被编造
                return f"MCP 工具不存在: {ref.server}/{ref.tool}"
            return ""  # mcp 未装配/unverified、skill/lesson：语法已过即宽松通过

    valid_tool_steps = 0
    for i, s in enumerate(steps, 1):
        raw = str(s.get("tool") or "").strip()
        if not raw:
            continue
        try:
            ref = parse_ref(raw)
        except CapabilityRefError as e:
            failures.append(f"第 {i} 步 tool 非法 ref（{e.code}）: {raw[:48]}")
            continue
        err = _check_tool(ref)
        if err:
            failures.append(f"第 {i} 步 {err}")
        else:
            valid_tool_steps += 1

    if valid_tool_steps == 0:
        failures.append("无任何步骤含合法 tool（至少一步须 tool 合法）")

    # 5) 占比 ≥ 60%
    exec_n = sum(1 for s in steps if _has_exec(s))
    ratio = exec_n / n if n else 0.0
    if ratio < MIN_EXEC_RATIO:
        failures.append(
            f"含 tool/check 的步骤占比 {ratio:.0%} < {MIN_EXEC_RATIO:.0%}（{exec_n}/{n}）")

    # 6) 第 1 步必须含 tool 或 check
    first = next((s for s in steps if s.get("order") == 1), steps[0])
    if not _has_exec(first):
        failures.append("第 1 步缺 tool/check（首步必须可执行或可验证）")

    # 告警（不拒绝）
    for i, s in enumerate(steps, 1):
        if not str(s.get("args_hint") or "").strip():
            warnings.append(f"第 {i} 步缺 args_hint")
        if not str(s.get("check") or "").strip():
            warnings.append(f"第 {i} 步缺 check")

    if failures:
        return GateResult.fail(failures, warnings)
    return GateResult.pass_(warnings)


# ══════════════════════════════════════════════════════════════════════════
# 门一：反事实门（§2.1）—— LLM 生成 + 四条硬校验
# ══════════════════════════════════════════════════════════════════════════

COUNTERFACTUAL_MIN_LEN = 12
COUNTERFACTUAL_MAX_SIM = 0.90

# 空泛词黑名单（§2.1 第 4 条）
VAGUE_WORDS: tuple[str, ...] = (
    "注意", "小心", "谨慎", "尽量", "应该", "需要",
    "建议", "确保", "完善", "优化", "规范",
)

_RE_CAP_REF = re.compile(r"(?:tool:(?:builtin|mcp):|skill:|lesson:)")
_RE_CALL = re.compile(r"[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*\(")
_RE_NUM = re.compile(r"\d+(?:\.\d+)?(?:%|ms|s|维|行|页|条|次)?")
_RE_ACRONYM = re.compile(r"(?<![A-Za-z0-9_])[A-Z]{2,}(?![A-Za-z0-9_])")
_RE_SNAKE = re.compile(
    r"(?<![A-Za-z0-9_])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![A-Za-z0-9_])")
_RE_DOMAIN = re.compile(r"[a-z0-9-]+\.(?:cn|com|org|gov|net)(?![A-Za-z0-9])")


@dataclass(frozen=True)
class Counterfactual:
    """反事实：`without`（若无此经验下次会怎么错）与 `correct`（正确做法）。"""

    without: str
    correct: str

    def to_dict(self) -> dict[str, str]:
        return {"without": self.without, "correct": self.correct}


def counterfactual_similarity(without: str, correct: str) -> float:
    """两句的字面相似度（difflib ratio，0–1）。≥0.90 视为自我重述。"""
    return difflib.SequenceMatcher(None, without or "", correct or "").ratio()


def _anchor_kinds(text: str, tool_names: set[str]) -> list[str]:
    """命中的具体性锚点类型（§2.1 第 3 条 + 域名补充）。

    锚点类型：capability_ref / tool_name（裸工具名）/ call_form / number /
    identifier（全大写缩略 or snake_case）/ domain。
    工具名/标识符用 ASCII 边界（`(?<![A-Za-z0-9_])`）—— `\b` 在中文语境不成立
    （"用file_read读"中 file_read 前后是中文，Unicode 下中文算 word 字符）。
    """
    hits: list[str] = []
    if not text:
        return hits
    if _RE_CAP_REF.search(text):
        hits.append("capability_ref")
    for n in tool_names:
        if n and re.search(
                rf"(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])", text):
            hits.append("tool_name")
            break
    if _RE_CALL.search(text):
        hits.append("call_form")
    if _RE_NUM.search(text):
        hits.append("number")
    if _RE_ACRONYM.search(text) or _RE_SNAKE.search(text):
        hits.append("identifier")
    if _RE_DOMAIN.search(text):
        hits.append("domain")
    return hits


def _vague_only(text: str) -> bool:
    """整句是否**仅由**空泛词 + 标点/空白构成（§2.1 第 4 条）。

    注意（实现警告）：**不得**"含任一空泛词即否决"——"建议"在业务语境是名词
    （"不构成投资建议"）。本函数只在**无锚点**时用于归类拒绝码
    `counterfactual_too_vague`。
    """
    t = re.sub(r"[\s，。、；：,.;:!?！？（）()“”\"'‘’\-—…·]+", "", text or "")
    for w in VAGUE_WORDS:
        t = t.replace(w, "")
    return len(t) == 0


def validate_counterfactual(
    cf: Any,
    *,
    registry: Any = None,
    local_tool_names: set[str] | None = None,
    mcp_tool_names: set[str] | None = None,
) -> GateResult:
    """门一（§2.1）四条硬校验（纯代码；LLM 输出之后跑）。

    1. `without` 与 `correct` 都非空且长度 ≥ 12 字符
    2. `similarity(without, correct) < 0.90`（自我重述无信息量）
    3. `without` 或 `correct` 至少命中一个具体性锚点（工具名裸写 / capability-ref /
       调用形态 / 数值 / 标识符 / 域名）
    4. 不得整句仅由空泛词构成（只在**无锚点**时作为拒绝码归类 —— 有锚点即通过，
       不因"建议"等词误杀）

    Args:
        cf: `Counterfactual` / dict / JSONB 字符串 / None。
        registry: M1 `CapabilityRegistry`（取本地 + 已装配 MCP 工具名）。
        local_tool_names: 本地工具名（无 registry 时用）。
        mcp_tool_names: 额外 MCP 工具名。

    Returns:
        `GateResult`；`code` 取值：
        `counterfactual_missing` / `counterfactual_too_short` /
        `counterfactual_restate` / `counterfactual_too_vague` /
        `counterfactual_no_anchor` / `ok`。
    """
    if isinstance(cf, str):
        try:
            cf = json.loads(cf)
        except Exception:  # noqa: BLE001
            cf = None
    if isinstance(cf, Counterfactual):
        without, correct = cf.without.strip(), cf.correct.strip()
    elif isinstance(cf, dict):
        without = str(cf.get("without") or "").strip()
        correct = str(cf.get("correct") or "").strip()
    else:
        return GateResult.fail(["counterfactual 缺失"], code="counterfactual_missing")

    if not without or not correct:
        return GateResult.fail(
            ["without / correct 均必填且非空"], code="counterfactual_missing")
    if len(without) < COUNTERFACTUAL_MIN_LEN or len(correct) < COUNTERFACTUAL_MIN_LEN:
        return GateResult.fail(
            [f"长度不足 {COUNTERFACTUAL_MIN_LEN} 字符"
             f"（without {len(without)} / correct {len(correct)}）"],
            code="counterfactual_too_short")

    sim = counterfactual_similarity(without, correct)
    if sim >= COUNTERFACTUAL_MAX_SIM:
        return GateResult.fail(
            [f"similarity {sim:.2f} ≥ 0.90（自我重述，无信息量）"],
            code="counterfactual_restate")

    # 工具名集合（本地 + live MCP）
    tool_names: set[str] = set()
    if registry is not None:
        local = getattr(registry, "local_tool_names", None)
        if local:
            tool_names |= set(local)
        for sid in registry.server_ids():
            names = registry.live_tools(sid)
            if names:
                tool_names |= set(names)
    if local_tool_names:
        tool_names |= set(local_tool_names)
    elif registry is None:
        from private_agent.core.capability_registry import collect_local_tool_names
        tool_names |= collect_local_tool_names()
    if mcp_tool_names:
        tool_names |= set(mcp_tool_names)

    anchors = _anchor_kinds(without, tool_names) + _anchor_kinds(correct, tool_names)
    if not anchors:
        # 无锚点 → 拒绝；仅用于归类拒绝码（有锚点则通过，不因空泛词误杀）
        vague = _vague_only(without) or _vague_only(correct)
        code = "counterfactual_too_vague" if vague else "counterfactual_no_anchor"
        return GateResult.fail(
            ["无具体性锚点（工具名 / capability-ref / 调用形态 / 数值 / 标识符 / 域名）"],
            code=code)
    return GateResult.pass_(code="ok")


_COUNTERFACTUAL_PROMPT = """你是经验反事实判定器。核心问题：**删掉这条经验，下次的做法会不同吗？**

先诚实判断"有没有信息量"，再输出 JSON：

- 若删掉后下次做法**会不同**（确实有可复用经验）：
  {{"without": "若无此经验，下次我会 <具体动作X>", "correct": "但正确做法是 <具体动作Y>"}}

- 若删掉后下次做法**不会不同**（闲聊/陪伴、单纯完成事实、流水账——本来照做就得那么做）：
  {{"without": "", "correct": ""}}

**不要为了填满格式而编造动作或工具名。** 宁可输出空，也不要硬凑。

当 without/correct 非空时，硬要求：
- 两句都要 ≥ 12 字，且不要几乎一样（不能自我重述）；
- 必须写出具体动作，至少含一个：工具名（如 file_read、code_execution、get_stock_financials）、
  能力引用（如 tool:builtin:code_execution）、函数调用（如 http.get(）、数值/阈值（如 429、0.55）、
  指标/字段名（如 ROE、status_code）、域名（如 gov.cn）；
- 不要泛泛而谈（"会更谨慎""下次要注意"这类不算）。

任务摘要: {summary}
经验正文: {content}
"""


def _parse_cf_json(raw: str) -> dict | None:
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip())
    m = re.search(r"\{.*\}", t, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(obj, dict):
        return None
    return obj


async def generate_counterfactual(
    *,
    task_summary: str,
    lesson_content: str = "",
    lesson_type: str = "success",
    llm_call: Any = None,
    cfg: dict | None = None,
) -> Counterfactual | None:
    """LLM 生成 counterfactual（§2.1 必填字段）；解析失败返回 None。"""
    if llm_call is None:
        if cfg is None:
            return None
        from private_agent.skills.signature import make_default_llm_call
        llm_call = make_default_llm_call(cfg)
    prompt = _COUNTERFACTUAL_PROMPT.format(
        summary=(task_summary or "")[:200],
        content=(lesson_content or "")[:500],
    )
    try:
        raw = await llm_call(prompt)
    except Exception as e:  # noqa: BLE001 - LLM 失败不阻断主流程
        logger.warning("generate_counterfactual LLM failed: %s", e)
        return None
    obj = _parse_cf_json(raw)
    if obj is None:
        return None  # 输出损坏（unparsable）→ 可重试
    # 解析成功但两字段都空 = LLM 判定"无信息量"（闲聊/流水账）—— 这不是损坏，
    # 返回空 Counterfactual 交给 validate 报 `counterfactual_missing`（明确拒绝、不重试）
    w = str(obj.get("without") or "").strip()
    c = str(obj.get("correct") or "").strip()
    return Counterfactual(without=w, correct=c)


async def gate_counterfactual(
    *,
    task_summary: str,
    lesson_content: str = "",
    lesson_type: str = "success",
    llm_call: Any = None,
    cfg: dict | None = None,
    registry: Any = None,
    local_tool_names: set[str] | None = None,
    mcp_tool_names: set[str] | None = None,
) -> GateResult:
    """门一入口：LLM 生成 + 四校验。

    LLM 未产出可解析结果 → 拒绝（`counterfactual_unparsable`），**直接丢弃**
    （§2.5：门一不通过不入库、不进任何降级存储）。
    """
    cf = await generate_counterfactual(
        task_summary=task_summary, lesson_content=lesson_content,
        lesson_type=lesson_type, llm_call=llm_call, cfg=cfg)
    if cf is None:
        return GateResult.fail(
            ["LLM 输出无法解析为 counterfactual JSON（门一直接丢弃）"],
            code="counterfactual_unparsable")
    return validate_counterfactual(
        cf, registry=registry,
        local_tool_names=local_tool_names, mcp_tool_names=mcp_tool_names)
