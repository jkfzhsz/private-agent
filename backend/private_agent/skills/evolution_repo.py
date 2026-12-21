"""Skill 经验沉淀仓库 - 自进化经验存储层（双轨进化）。

Source: plan/2026-08-11-dialogue-self-evolution-improvement Task 1.1
对应参考文档第一类路线（经验/Skill 存储型）：
- AutoSkill 的"经验存储"理念
- EvoSkill 的 Proposer Agent 反思后落地经验
- CoEvoSkills 的 Add/Merge/Discard 机制

双轨进化（2026-08-11）：
- lesson_category='domain_skill'：领域智能体（子瞻/白圭/清和）的专业技巧经验
- lesson_category='project_evolution'：无涯（主智能体）的项目级进化经验
- lesson_category='cross_domain'：跨领域可迁移经验（scope='global'）

经验类型：
- success: 成功模式（可复用的工作流/工具链）
- failure: 失败教训（避免重复犯错）
- correction: 用户纠正（模型行为修正）
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

import asyncpg

from private_agent.observability.logging import setup_logger

logger = setup_logger(__name__)


# scope 与 lesson_category 的合法映射（应用层校验，与 DB CHECK 约束一致）
_SCOPE_CATEGORY_MAP = {
    "monitor": "project_evolution",
    "office": "domain_skill",
    "data_analysis": "domain_skill",
    "frontend_design": "domain_skill",
    "global": "cross_domain",
}


@dataclass
class SkillLesson:
    """单条经验记录（双轨：领域技巧 or 项目进化）。

    2026-12-13 能力契约扩展（docs/spec-2026-12-13-task-signature-and-gates.md）：
    family / tool_fingerprint / procedure / legacy / similarity 为新增字段，
    老记录取默认值（family=None、procedure=[]、legacy=False）。
    """
    scope: str
    task_summary: str
    lesson_type: str  # success / failure / correction
    lesson_content: str
    lesson_category: str = "domain_skill"  # domain_skill / project_evolution / cross_domain
    tool_chain: list[str] = field(default_factory=list)
    source_session_id: int | None = None
    source_turn: int | None = None
    id: int | None = None
    is_active: bool = True
    importance: float = 0.5
    created_at: str | None = None
    # ── 能力契约字段（2026-12-13）────────────────────────────────────────
    family: str | None = None
    tool_fingerprint: str | None = None
    procedure: list[dict] = field(default_factory=list)
    counterfactual: dict | None = None  # {"without": ..., "correct": ...}（门一产物）
    legacy: bool = False
    input_kind: str | None = None      # §1.3（代码推导）
    output_kind: str | None = None     # §1.3
    vec: list[float] | None = None     # canonical_text 向量（1024）
    vec_model: str | None = None       # 与 vec 同存
    divergence_of: int | None = None   # 门三分歧：方法与哪条经验不同（§2.4）
    similarity: float | None = None  # 仅向量检索时填充（1 - cosine distance）


# 显式列清单：避免 SELECT * 把 1024 维向量每行带出来（295 行 ≈ 1.2MB 无谓传输）
_LESSON_COLS = """
    id, scope, lesson_category, task_summary, lesson_type, lesson_content,
    tool_chain, source_session_id, source_turn, is_active, importance,
    created_at, family, tool_fingerprint, procedure, counterfactual, legacy
"""


class EvolutionRepo:
    """经验沉淀仓库：CRUD + 检索 + Add/Merge/Discard（双轨支持）。"""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn

    async def add(self, lesson: SkillLesson) -> int:
        """添加经验记录，返回 id。

        应用层校验 scope 与 lesson_category 一致性（与 DB CHECK 约束互为防御）。
        """
        expected_category = _SCOPE_CATEGORY_MAP.get(lesson.scope)
        if expected_category and lesson.lesson_category != expected_category:
            raise ValueError(
                f"scope-category mismatch: scope={lesson.scope} requires "
                f"lesson_category={expected_category}, got {lesson.lesson_category}"
            )

        # 2026-12-15 M4: 扩展写入能力契约字段（family/procedure/counterfactual/
        # io_kind/fingerprint/vec/vec_model/divergence_of）。vec 须以 pgvector
        # 字面量字符串绑定（asyncpg 不能把 list 直接绑 ::vector）。
        vec_literal: str | None = None
        if lesson.vec:
            vec_literal = "[" + ",".join(f"{float(x):.6f}" for x in lesson.vec) + "]"
        row = await self._conn.fetchrow(
            """
            INSERT INTO skill_lessons
                (scope, lesson_category, task_summary, lesson_type, lesson_content,
                 tool_chain, source_session_id, source_turn, importance,
                 family, input_kind, output_kind, tool_fingerprint, procedure,
                 counterfactual, vec, vec_model, divergence_of, legacy)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9,
                    $10, $11, $12, $13, $14::jsonb,
                    $15::jsonb, $16::text::vector, $17, $18, $19)
            RETURNING id
            """,
            lesson.scope,
            lesson.lesson_category,
            lesson.task_summary,
            lesson.lesson_type,
            lesson.lesson_content,
            json.dumps(lesson.tool_chain, ensure_ascii=False),
            lesson.source_session_id,
            lesson.source_turn,
            lesson.importance,
            lesson.family,
            lesson.input_kind,
            lesson.output_kind,
            lesson.tool_fingerprint,
            json.dumps(lesson.procedure, ensure_ascii=False),
            (json.dumps(lesson.counterfactual, ensure_ascii=False)
             if lesson.counterfactual else None),
            vec_literal,
            lesson.vec_model,
            lesson.divergence_of,
            lesson.legacy,
        )
        lesson_id = row["id"]
        logger.info(
            "skill_lesson_added id=%s scope=%s category=%s type=%s",
            lesson_id, lesson.scope, lesson.lesson_category, lesson.lesson_type,
        )
        return lesson_id

    async def get(self, lesson_id: int) -> SkillLesson | None:
        """按 id 获取经验记录。"""
        row = await self._conn.fetchrow(
            "SELECT * FROM skill_lessons WHERE id = $1", lesson_id
        )
        if row is None:
            return None
        return self._row_to_lesson(row)

    async def search_by_scope(
        self, scope: str, limit: int = 10
    ) -> list[SkillLesson]:
        """按场景检索经验（按重要性 + 时间排序）。"""
        rows = await self._conn.fetch(
            f"""
            SELECT {_LESSON_COLS} FROM skill_lessons
            WHERE scope = $1 AND is_active = TRUE
            ORDER BY importance DESC, created_at DESC
            LIMIT $2
            """,
            scope, limit,
        )
        return [self._row_to_lesson(r) for r in rows]

    async def search_by_keyword(
        self, keyword: str, scope: str | None = None, limit: int = 10
    ) -> list[SkillLesson]:
        """按关键词检索经验（ILIKE 模糊匹配）。

        2026-12-13 起仅作向量检索的**兜底**路径：中文表述差异大，子串命中率低
        （实测 `search_lessons` 历史调用仅 39 次，多数是召不到才放弃）。
        """
        pattern = f"%{keyword}%"
        if scope:
            rows = await self._conn.fetch(
                f"""
                SELECT {_LESSON_COLS} FROM skill_lessons
                WHERE is_active = TRUE AND scope = $1
                  AND (task_summary ILIKE $2 OR lesson_content ILIKE $2)
                ORDER BY importance DESC, created_at DESC
                LIMIT $3
                """,
                scope, pattern, limit,
            )
        else:
            rows = await self._conn.fetch(
                f"""
                SELECT {_LESSON_COLS} FROM skill_lessons
                WHERE is_active = TRUE
                  AND (task_summary ILIKE $1 OR lesson_content ILIKE $1)
                ORDER BY importance DESC, created_at DESC
                LIMIT $2
                """,
                pattern, limit,
            )
        return [self._row_to_lesson(r) for r in rows]

    async def search_by_vector(
        self,
        vec: list[float],
        *,
        vec_model: str,
        scope: str | None = None,
        family: str | None = None,
        limit: int = 10,
        min_similarity: float = 0.55,
        oversample: int = 3,
    ) -> list[SkillLesson]:
        """语义检索（2026-12-13 新增，spec §1.1 canonical_text 向量）。

        设计要点：
        - 只比较 `vec_model` 相同的记录：跨模型向量不可比，混算会得到无意义排序。
        - 先 ANN 取 `limit*oversample`，再在 Python 侧按 `min_similarity` 过滤 ——
          HNSW 的排序已经是近似，把相似度条件写进 WHERE 反而挡住索引。
        - `legacy` 记录照常可召回（spec §4.5：legacy 可检索、不可作 canonical）。

        Args:
            vec: 查询向量（1024 维，`EmbeddingService.embed_single` 输出）。
            vec_model: 当前模型标识，用于排除异模型向量。
            scope: 限定场景（None = 不限）。
            family: 限定任务族（None = 不限）。
            limit: 返回条数。
            min_similarity: 相似度下限，低于此值视为无关。
            oversample: ANN 过采样倍数。

        Returns:
            按相似度降序的经验列表，`similarity` 已填充。
        """
        literal = "[" + ",".join(f"{x:.6f}" for x in vec) + "]"
        rows = await self._conn.fetch(
            f"""
            SELECT {_LESSON_COLS},
                   1 - (vec <=> $1::text::vector) AS similarity
            FROM skill_lessons
            WHERE is_active = TRUE
              AND vec IS NOT NULL
              AND vec_model = $2
              AND ($3::text IS NULL OR scope = $3)
              AND ($4::text IS NULL OR family = $4)
            ORDER BY vec <=> $1::text::vector
            LIMIT $5
            """,
            literal, vec_model, scope, family, max(1, limit) * max(1, oversample),
        )
        out: list[SkillLesson] = []
        for r in rows:
            sim = float(r["similarity"])
            if sim < min_similarity:
                continue
            lesson = self._row_to_lesson(r)
            lesson.similarity = sim
            out.append(lesson)
            if len(out) >= limit:
                break
        return out

    async def search_by_filters(
        self,
        scope: str | None = None,
        family: str | None = None,
        limit: int = 10,
    ) -> list[SkillLesson]:
        """按场景/任务族列举经验（无查询词时用，importance 降序）。"""
        rows = await self._conn.fetch(
            f"""
            SELECT {_LESSON_COLS} FROM skill_lessons
            WHERE is_active = TRUE
              AND ($1::text IS NULL OR scope = $1)
              AND ($2::text IS NULL OR family = $2)
            ORDER BY importance DESC, created_at DESC
            LIMIT $3
            """,
            scope, family, limit,
        )
        return [self._row_to_lesson(r) for r in rows]

    async def discard(self, lesson_id: int) -> None:
        """软删除经验记录（is_active = FALSE）。"""
        await self._conn.execute(
            "UPDATE skill_lessons SET is_active = FALSE, updated_at = now() WHERE id = $1",
            lesson_id,
        )
        logger.info("skill_lesson_discarded id=%s", lesson_id)

    async def merge(
        self, source_id: int, target_id: int, merged_content: str
    ) -> None:
        """合并两条经验：内容写入 target，source 软删除。"""
        async with self._conn.transaction():
            await self._conn.execute(
                """
                UPDATE skill_lessons
                SET lesson_content = $1, updated_at = now()
                WHERE id = $2
                """,
                merged_content, target_id,
            )
            await self._conn.execute(
                "UPDATE skill_lessons SET is_active = FALSE, updated_at = now() WHERE id = $1",
                source_id,
            )
            logger.info(
                "skill_lesson_merged source=%s target=%s", source_id, target_id
            )

    @staticmethod
    def _row_to_lesson(row: asyncpg.Record) -> SkillLesson:
        tool_chain = row["tool_chain"] if isinstance(row["tool_chain"], list) else []

        def _opt(key: str, default=None):
            """兼容未 SELECT 新列的老查询（如自定义 fetchrow）。"""
            try:
                return row[key]
            except (KeyError, IndexError):
                return default

        def _cf(v):
            if v is None:
                return None
            if isinstance(v, str):
                try:
                    v = json.loads(v)
                except Exception:  # noqa: BLE001
                    return None
            return v if isinstance(v, dict) else None

        proc = _opt("procedure") or []
        if isinstance(proc, str):
            try:
                proc = json.loads(proc)
            except Exception:  # noqa: BLE001 - 脏数据降级为空
                proc = []
        return SkillLesson(
            id=row["id"],
            scope=row["scope"],
            lesson_category=row["lesson_category"],
            task_summary=row["task_summary"],
            lesson_type=row["lesson_type"],
            lesson_content=row["lesson_content"],
            tool_chain=tool_chain,
            source_session_id=row["source_session_id"],
            source_turn=row["source_turn"],
            is_active=row["is_active"],
            importance=row["importance"],
            created_at=str(row["created_at"]) if row["created_at"] else None,
            family=_opt("family"),
            tool_fingerprint=_opt("tool_fingerprint"),
            procedure=proc if isinstance(proc, list) else [],
            counterfactual=_cf(_opt("counterfactual")),
            legacy=bool(_opt("legacy", False)),
        )
