"""GatePipeline：三条硬门串联 + 决策（spec §2 / §2.5）。

写入链路唯一入口（`react_loop.py` 的 `_maybe_reflect` 在 `EvolutionRepo.add` 之前调用）：

    decision = await pipeline.check(draft, conn=conn)

流程（全部通过才入库）：

1. **门一** 反事实门（LLM + 四校验）：`counterfactual` 缺失时先 LLM 生成
2. **门二** 可执行门（纯代码六校验）：`procedure`
3. **签名** `TaskSignature`（family 缺失时 LLM 判定；io_kind / fingerprint 代码推导；
   `vec = embed(canonical_text)`）
4. **门三** 新颖性门（纯代码 top-3 + 双阈值三分类）

决策（§2.5）：

| 门 | 不通过 | 动作 |
|---|---|---|
| 门一 | 反事实不成立 | **直接丢弃**（不入库、不进任何降级存储） |
| 门二 | procedure 不合格 | **直接丢弃** |
| 门三 | 判定为重复 | `merge`（合并，不新增） |
| 门三 | 分歧 | 新增 + `divergence_of = target_id`（不拦截） |
| 通过 | — | `add` |

被拒内容的留痕（`gate_rejected` 事件）由调用方按 `decision.failed_gate` 写 ——
本模块不碰事件存储（`session_id` / `turn` 属于调用方上下文）。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

from private_agent.skills.gates import (
    Counterfactual,
    GateResult,
    gate_executability,
    gate_novelty,
    generate_counterfactual,
    validate_counterfactual,
)
from private_agent.skills.signature import (
    build_signature,
    classify_family,
)

logger = logging.getLogger(__name__)

__all__ = ["LessonDraft", "GateDecision", "GatePipeline"]

_EMBED_MODEL_DEFAULT = "BAAI/bge-small-zh-v1.5"


@dataclass(frozen=True)
class LessonDraft:
    """待沉淀的经验草稿（写入链路上游产出）。

    Attributes:
        task_summary: 任务摘要。
        lesson_content: 经验正文。
        lesson_type: `success` / `failure` / `correction`。
        scene: 场景（DB 列 `scope`）。
        family: 已有判定可传入（None → pipeline 内 LLM 判定）。
        procedure: 结构化步骤（上游 LLM 抽取；门二校验对象）。
        counterfactual: 已有反事实可传入（None → 门一 LLM 生成）。
        tool_refs: 工具引用列表（算指纹）。
        tool_calls: 工具调用（推 io_kind 与产出事件）。
    """

    task_summary: str
    lesson_content: str = ""
    lesson_type: str = "success"
    scene: str = "office"
    family: str | None = None
    procedure: Any = None
    counterfactual: Any = None
    tool_refs: Any = ()
    tool_calls: Any = ()


@dataclass(frozen=True)
class GateDecision:
    """三门决策结果（调用方据此入库 / 合并 / 丢弃 + 留痕）。

    Attributes:
        action: `add` / `merge` / `divergence` / `drop`。
        failed_gate: drop 时哪道门拒绝（1/2/3）；否则 None。
        code: 拒绝码（门一 `counterfactual_*` / 门二 `executability` / 门三）。
        reason: 人可读原因（写日志/事件）。
        family/scene/io_kind/fingerprint/vec/vec_model: 签名字段（add/divergence 入库用）。
        procedure/counterfactual: 通过门后的字段。
        target_id/cos/threshold/tightened: 门三结果（merge/divergence）。
        warnings: 告警（不拒绝）。
    """

    action: Literal["add", "merge", "divergence", "drop"]
    failed_gate: int | None = None
    code: str = ""
    reason: str = ""
    family: str = ""
    scene: str = ""
    procedure: tuple = ()
    counterfactual: dict | None = None
    input_kind: str = ""
    output_kind: str = ""
    fingerprint: str | None = None
    vec: tuple = ()
    vec_model: str = ""
    target_id: int | None = None
    cos: float | None = None
    threshold: float | None = None
    tightened: bool = False
    warnings: tuple[str, ...] = ()

    @property
    def dropped(self) -> bool:
        return self.action == "drop"


class GatePipeline:
    """三门串联。依赖注入以便测试与复用（不建全局单例）。

    Args:
        registry: M1 `CapabilityRegistry`（内置/实时 MCP 工具名单）。
        llm_call: `async (prompt) -> str`；None 时用 `cfg` 走默认链。
        embed_fn: `async (text) -> list[float]`；None 时由 `cfg` 构造 EmbeddingService。
        cfg: 合并配置（给 classify_family / 默认 LLM / 默认 embed 用）。
        vec_model: 向量模型标识（随 vec 一起存）。
    """

    def __init__(
        self,
        *,
        registry: Any = None,
        llm_call: Callable[[str], Awaitable[str]] | None = None,
        embed_fn: Callable[[str], Awaitable[list[float]]] | None = None,
        cfg: dict | None = None,
        vec_model: str = _EMBED_MODEL_DEFAULT,
    ) -> None:
        self.registry = registry
        self.llm_call = llm_call
        self._embed_fn = embed_fn
        self.cfg = cfg
        self.vec_model = vec_model

    def _embed(self) -> Callable[[str], Awaitable[list[float]]]:
        if self._embed_fn is not None:
            return self._embed_fn
        from private_agent.knowledge.factory import build_embedding_service

        svc = build_embedding_service()

        async def _e(text: str) -> list[float]:
            return list(await svc.embed_single(text))

        self._embed_fn = _e
        return _e

    async def check(self, draft: LessonDraft, *, conn: Any) -> GateDecision:
        """跑完整条门链，返回决策。**不抛异常**：内部失败按 drop 返回。

        Args:
            draft: 经验草稿。
            conn: asyncpg 连接（门三候选检索）。
        """
        try:
            return await self._check(draft, conn)
        except Exception as e:  # noqa: BLE001 - 门链失败绝不阻断对话
            logger.warning("GatePipeline.check 异常，按 drop 处理: %s", e)
            return GateDecision(
                action="drop", failed_gate=None,
                code="pipeline_error", reason=f"门链异常: {type(e).__name__}: {e}",
            )

    async def _check(self, draft: LessonDraft, conn: Any) -> GateDecision:
        # ── 门一：反事实 ──────────────────────────────────────────────
        cf: Any = draft.counterfactual
        if cf is None:
            cf = await generate_counterfactual(
                task_summary=draft.task_summary,
                lesson_content=draft.lesson_content,
                lesson_type=draft.lesson_type,
                llm_call=self.llm_call, cfg=self.cfg)
        g1: GateResult
        if cf is None:
            g1 = GateResult.fail(
                ["LLM 输出无法解析为 counterfactual JSON（门一直接丢弃）"],
                code="counterfactual_unparsable")
        else:
            g1 = validate_counterfactual(cf, registry=self.registry)
        if not g1.passed:
            return GateDecision(
                action="drop", failed_gate=1, code=g1.code,
                reason="; ".join(g1.failures)[:300],
                warnings=g1.warnings)

        if isinstance(cf, Counterfactual):
            cf_dict = cf.to_dict()
        elif isinstance(cf, dict):
            cf_dict = {"without": str(cf.get("without") or "").strip(),
                       "correct": str(cf.get("correct") or "").strip()}
        else:
            cf_dict = None

        # ── 门二：可执行 ──────────────────────────────────────────────
        g2 = gate_executability(draft.procedure, registry=self.registry)
        if not g2.passed:
            return GateDecision(
                action="drop", failed_gate=2, code="executability",
                reason="; ".join(g2.failures)[:300],
                warnings=g2.warnings)

        # ── 签名 ──────────────────────────────────────────────────────
        family = draft.family or await classify_family(
            draft.task_summary, draft.lesson_content,
            llm_call=self.llm_call, cfg=self.cfg)
        sig = await build_signature(
            family=family, scene=draft.scene,
            task_summary=draft.task_summary,
            lesson_content=draft.lesson_content,
            tool_refs=draft.tool_refs, tool_calls=draft.tool_calls,
            embed_fn=self._embed(), vec_model=self.vec_model,
            llm_call=self.llm_call, cfg=self.cfg,
            family_already=True,
        )

        # ── 门三：新颖性 ──────────────────────────────────────────────
        d3 = await gate_novelty(
            conn, family=sig.family, scene=sig.scene,
            vec=sig.vec, vec_model=sig.vec_model,
            tool_fingerprint=sig.tool_fingerprint,
            procedure=draft.procedure)

        proc = draft.procedure
        if isinstance(proc, str):
            import json as _json   # JSONB 字符串（asyncpg 读回）→ 列表
            try:
                proc = _json.loads(proc)
            except Exception:  # noqa: BLE001
                proc = []

        base = dict(
            family=sig.family, scene=sig.scene,
            procedure=tuple(proc or ()), counterfactual=cf_dict,
            input_kind=sig.input_kind, output_kind=sig.output_kind,
            fingerprint=sig.tool_fingerprint, vec=sig.vec,
            vec_model=sig.vec_model,
            target_id=d3.target_id, cos=d3.cos, threshold=d3.threshold,
            tightened=d3.tightened,
            warnings=g1.warnings + g2.warnings,
        )
        if d3.action == "merge":
            return GateDecision(action="merge", code="merge", reason=d3.reason, **base)
        if d3.action == "divergence":
            return GateDecision(action="divergence", code="divergence",
                                reason=d3.reason, **base)
        return GateDecision(action="add", code="new", reason=d3.reason, **base)
