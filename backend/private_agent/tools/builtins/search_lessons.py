"""search_lessons 内置工具：经验检索（2026-12-13 改为向量语义优先）。

改造前：`LIKE` 子串匹配 —— 中文表述差异大，命中率低（历史调用 39 次，多数召不到）。
改造后：**向量语义检索优先，关键词兜底**，并输出结构化 procedure 供直接复用。

依据：docs/spec-2026-12-13-task-signature-and-gates.md §1.1（canonical_text 向量）
     与 §2.2（procedure 结构）。向量 1024 维，模型固定 bge-small-zh-v1.5；
      跨模型向量不可比，故按 `vec_model` 严格过滤。

设计取舍：
- **不常驻注入，按需检索**：一条经验平均 5 步 procedure，常驻会挤爆上下文；
  模型在"准备动手前"调用本工具即可。
- **相似度下限 0.55**：低于是噪声。SQL 侧 ANN 过采样后 Python 侧过滤，
  避免把相似度条件写进 WHERE 挡住 HNSW 索引。
- **无 query 时退化为列举**：按 scope / family 列该域全部经验（原 search_by_scope 行为）。
"""
from __future__ import annotations

from private_agent.config import loader
from private_agent.observability.logging import setup_logger
from private_agent.skills.evolution_repo import EvolutionRepo, SkillLesson
from private_agent.storage import db
from private_agent.tools.defs import ToolDef, ToolResult

__all__ = ["SEARCH_LESSONS_TOOL", "format_lessons"]

logger = setup_logger("private_agent.tools.search_lessons")

_DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"
_EMB_SVC = None  # 进程级单例：避免每次检索重复拉起 embedding worker 池


def _get_embedding_svc():
    """懒加载 embedding 服务（构建失败交由调用方降级关键词检索）。"""
    global _EMB_SVC
    if _EMB_SVC is None:
        from private_agent.knowledge.factory import build_embedding_service

        _EMB_SVC = build_embedding_service()
    return _EMB_SVC


def _vec_model_of(cfg: dict) -> str:
    emb = (cfg.get("kb") or {}).get("embedding") or {}
    return str(emb.get("local_default") or _DEFAULT_MODEL)


def _fmt_tool(ref: str) -> str:
    """capability-ref → 可读短名（原 ref 不丢语义，只是去掉命名空间前缀）。"""
    if ref.startswith("tool:builtin:"):
        return ref.split("tool:builtin:", 1)[1]
    if ref.startswith("tool:mcp:"):
        return ref.split("tool:mcp:", 1)[1]
    return ref


def _mk_resolver(registry, unresolved: list | None = None):
    """使用侧严格解析（spec §1.6.3 / A8）：tool ref → None（当前可用）| 拒绝码。

    语义：
    - 内置工具不在注册表 → `builtin_unknown`
    - MCP server 未配置 → `mcp_unconfigured`；disabled → `mcp_disabled`；
      拿不到实时名单 → `mcp_unverified`；名不在 live 名单 → `mcp_tool_unknown`
    - ref 语法非法 → `Code`（CapabilityRefError.code）
    - 解析通过 → None

    `unresolved` 传入 list 时会 append `(ref, code)`（handler 用于日志留痕）。

    注意：`mcp_unverified`（拿不到实时工具清单）也按不可用标注 —— 宁可让模型
    看到「无法确认这个工具现在能不能用」，也不要静默给出可能过时的方法。
    """
    from private_agent.core.capability_ref import CapabilityRefError, parse_ref

    def _resolve(tool_ref: str):
        t = str(tool_ref or "").strip()
        if not t:
            return None
        try:
            ref = parse_ref(t)
        except CapabilityRefError as e:
            if unresolved is not None:
                unresolved.append((t, e.code))
            return e.code
        r = registry.resolve(ref)
        if r.ok:
            return None
        if unresolved is not None:
            unresolved.append((t, r.code))
        return r.code

    return _resolve


def format_lessons(
    lessons: list[SkillLesson],
    mode: str,
    *,
    resolver=None,
) -> str:
    """把经验列表格式化为模型可消费的文本。

    Args:
        lessons: 命中的经验。
        mode: 检索方式标签（向量/关键词兜底/列举/检索）。
        resolver: 使用侧严格解析（spec §1.6.3 / A8）——
            `callable(tool_ref) -> str | None`：返回 None 表示当前可用；
            返回非空拒绝码（如 `mcp_unconfigured` / `builtin_unknown`）时，
            该步骤显式标注「⚠️当前不可用（code）」。**不得静默降级**。
            None = 不做解析（向后兼容旧调用方/测试）。
    """
    if not lessons:
        return ""
    blocks = [f"找到 {len(lessons)} 条相关经验（{mode}检索）："]
    for i, lesson in enumerate(lessons, 1):
        tags = []
        if lesson.family:
            tags.append(lesson.family)
        tags.append(lesson.lesson_type)
        if lesson.similarity is not None:
            tags.append(f"相似度 {lesson.similarity:.2f}")
        if lesson.legacy:
            tags.append("legacy（无结构化步骤）")
        blocks.append(f"\n## 经验 {i} [{' | '.join(tags)}]")
        blocks.append(f"任务: {lesson.task_summary}")
        if lesson.procedure:
            blocks.append("做法（按此执行，不要重新设计方法）:")
            for step in lesson.procedure:
                if not isinstance(step, dict):
                    continue
                line = f"  {step.get('order', '?')}. {step.get('action') or ''}"
                extras = []
                tool = step.get("tool") or ""
                hint = step.get("args_hint") or ""
                chk = step.get("check") or ""
                if tool:
                    code = resolver(tool) if resolver is not None else None
                    if code:
                        # A8：未装配/未配置 → 显式标注，模型看到的是"这步现在跑不了"
                        extras.append(
                            f"工具={_fmt_tool(tool)} ⚠️当前不可用（{code}）")
                    else:
                        extras.append(f"工具={_fmt_tool(tool)}")
                if hint:
                    extras.append(f"参数={hint}")
                if chk:
                    extras.append(f"验证={chk}")
                if extras:
                    line += f"（{'；'.join(extras)}）"
                blocks.append(line)
        else:
            blocks.append(f"要点: {lesson.lesson_content}")
        chain = [
            (t.get("name") if isinstance(t, dict) else str(t))
            for t in (lesson.tool_chain or [])
        ]
        chain = [c for c in chain if c]
        if chain:
            blocks.append(f"工具链: {' → '.join(chain)}")
        cf = lesson.counterfactual or {}
        if isinstance(cf, dict) and cf.get("without"):
            # 门一产物：说明"不按这条做会怎样"，帮助模型判断采纳价值
            blocks.append(f"不采纳的后果: {cf.get('without')}")
            if cf.get("correct"):
                blocks.append(f"正确做法: {cf.get('correct')}")
        blocks.append("")
    blocks.append(
        "使用要求：若当前任务与上述经验同类，按其 procedure 执行，不要另创方法；"
        "若执行中发现步骤不适用，说明原因再偏离。"
    )
    return "\n".join(blocks)


async def _search_lessons_handler(args: dict) -> ToolResult:
    """检索历史经验并返回结构化步骤。

    Args:
        args: query(自然语言主参数) / keyword(兼容旧名) / scope / family /
              mode(auto|vector|keyword) / limit。

    Returns:
        格式化后的经验文本；无结果时返回引导语而非报错。
    """
    query = str(args.get("query") or args.get("keyword") or "").strip()
    scope = args.get("scope") or None
    family = args.get("family") or None
    mode = str(args.get("mode") or "auto").strip().lower()
    if mode not in ("auto", "vector", "keyword"):
        mode = "auto"
    try:
        limit = int(args.get("limit") or 5)
    except (TypeError, ValueError):
        limit = 5
    limit = max(1, min(20, limit))

    if not query and not scope and not family:
        return ToolResult(output="", error="query / scope / family 至少提供一个")

    try:
        cfg = loader.load_config()
        conn = await db.connect(cfg)
    except Exception as e:  # noqa: BLE001
        return ToolResult(
            output="", error=f"Database connection failed: {type(e).__name__}: {e}"
        )

    try:
        repo = EvolutionRepo(conn)
        lessons: list[SkillLesson] = []
        used = ""

        if query and mode in ("auto", "vector"):
            try:
                svc = _get_embedding_svc()
                vec = await svc.embed_single(query)
                lessons = await repo.search_by_vector(
                    vec,
                    vec_model=_vec_model_of(cfg),
                    scope=scope,
                    family=family,
                    limit=limit,
                )
                if lessons:
                    used = "向量"
            except Exception as e:  # noqa: BLE001 - 向量不可用则静默降级
                logger.warning("vector_search_failed fallback=keyword err=%s", e)

        if not lessons and query and mode in ("auto", "keyword"):
            lessons = await repo.search_by_keyword(
                keyword=query, scope=scope, limit=limit
            )
            if lessons:
                used = "关键词兜底"

        if not lessons and not query:
            lessons = await repo.search_by_filters(
                scope=scope, family=family, limit=limit
            )
            if lessons:
                used = "列举"

        # 2026-12-15 M5(A8): 使用侧严格解析 —— 合并配置（runtime 覆盖）构造
        # 能力注册表，逐步骤解析 tool ref；未装配的显式标注「当前不可用」。
        # 解析器构造失败也不静默：退化为「unverified」标注（宁可说"无法确认"）。
        resolver = None
        unresolved: list[tuple[str, str]] = []
        try:
            from private_agent.core.capability_registry import CapabilityRegistry

            merged_cfg = await loader.load_config_with_overrides(conn)
            resolver = _mk_resolver(CapabilityRegistry(merged_cfg), unresolved)
        except Exception as e:  # noqa: BLE001
            logger.warning("lesson_resolver_unavailable err=%s", e)

            def _unverified(tool_ref: str):
                return "unverified" if str(tool_ref or "").strip() else None

            resolver = _unverified
    except Exception as e:  # noqa: BLE001
        return ToolResult(
            output="", error=f"Lesson search failed: {type(e).__name__}: {e}"
        )
    finally:
        await conn.close()

    if not lessons:
        return ToolResult(
            output="无相关经验记录。基于模型自身能力处理任务；任务完成后若存在"
                   "「若无此经验下次做法会不同」的反事实差异，再按门一/门二沉淀。"
        )
    # 2026-12-15 fix: 先 format_lessons（resolver 此刻才被调用并往 unresolved 填项），
    # 之后再据 unresolved 打日志 —— 旧顺序（先 if unresolved 后 format）恒为 0 次。
    out = format_lessons(lessons, used or "检索", resolver=resolver)
    if unresolved:
        logger.warning(
            "lessons_unresolved_steps n=%d codes=%s sample=%s",
            len(unresolved),
            sorted({c for _, c in unresolved}),
            [t for t, _ in unresolved][:5],
        )
    return ToolResult(output=out)


SEARCH_LESSONS_TOOL = ToolDef(
    name="search_lessons",
    description=(
        "检索历史任务经验（进化经验库）。**动手前先查**：做过同类任务的话，"
        "这里存着可复用的 procedure（步骤 + 工具 + 参数 + 验证点）与失败教训。\n"
        "- query: 用自然语言描述你要做的事（语义检索，措辞不同也能召回）\n"
        "- scope: 场景限定 monitor/office/data_analysis/frontend_design/global（可选）\n"
        "- family: 任务族限定 doc_edit/data_derive/info_collect/visual_output/"
        "code_debug/env_ops/orchestrate/doc_translate/code_modify/memory_ops/"
        "academic_coach（可选，比 scope 更精准）\n"
        "- limit: 返回条数，默认 5，最大 20\n"
        "召回后按其 procedure 执行，不要另创方法——同类任务结果偏差正是这样产生的。"
    ),
    parameters_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "自然语言描述当前要做的任务（语义检索）",
            },
            "keyword": {
                "type": "string",
                "description": "兼容旧参数，等同 query，二选一即可",
            },
            "scope": {
                "type": "string",
                "description": "场景限定，可选",
                "enum": [
                    "monitor", "office", "data_analysis",
                    "frontend_design", "global",
                ],
            },
            "family": {
                "type": "string",
                "description": "任务族限定，可选",
                "enum": [
                    "doc_edit", "data_derive", "info_collect", "visual_output",
                    "code_debug", "env_ops", "orchestrate", "doc_translate",
                    "code_modify", "memory_ops", "academic_coach", "other",
                ],
            },
            "mode": {
                "type": "string",
                "description": "auto(默认，向量优先降级关键词) / vector / keyword",
                "enum": ["auto", "vector", "keyword"],
            },
            "limit": {
                "type": "integer",
                "description": "返回条数，默认 5，最大 20",
            },
        },
    },
    handler=_search_lessons_handler,
    safety_level="readonly",
    risk_level="low",
)
