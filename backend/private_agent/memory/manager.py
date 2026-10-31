"""蓝图 §4.2/§4.4/§4.5 MemoryManager - 记忆提取/淘汰/注入。

核心职责:
- maybe_extract: 每 EXTRACT_INTERVAL_TURNS 轮自动触发提取(§4.2)
- on_session_end: 会话结束触发提取(§4.2)
- manual_extract: UI 手动触发提取(§4.2)
- evict_memories: 提取后淘汰(§4.4)
- load_user_memories: 会话启动时注入(§4.5)

0.5.0 M1(2026-08-08): 场景独立记忆。
- 提取按会话场景打标(scope = locked_skill_name / global);
- 注入策略(用户确认): 全局只注入"身份+核心偏好"画像(默认 2 条),
  其余配额全给场景记忆(默认 8 条), 比例存 memory.inject_ratio 可配;
  全局其他内容按需检索(memory_search / search_knowledge)。
0.5.0 M3: 驱逐前巩固归档(摘要入 user_memories_archive 再 deactivate);
注入排序(importance × 时间衰减) + 内容去重。
"""
from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from private_agent.memory.memories_repo import (
    MEMORY_TYPES,
    SCENE_KEYS,
    TYPE_IMPORTANCE_MAP,
    MemoriesRepo,
    Memory,
)

__all__ = ["MemoryManager", "bigrams", "jaccard", "extract_query_tokens"]


# ── 2026-10-11 记忆召回升级: 确定性文本相似度工具 ─────────────────────────
# 口径说明: 字符 bigram Jaccard, 不用 embedding / 不调 LLM。
# 理由: ① 7.6GB 内存红线已定死 bge-small-zh-v1.5 为唯一 embedding 模型,
#      不为 201 条量级的记忆库再开一路模型; ② 确定性 = 可测、可复现、
#      零 token 成本; ③ 无外部依赖, 测试无需 mock。
# 校准依据见 docs/next-phase-plan-2026-10-11-memory-recall-upgrade.md §二
# (生产 201 条实测: 平台区 0.68~0.72, 选定 0.70)。

_WS_RE = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    """归一化: 去首尾空白 + 内部连续空白折叠为单空格 + 转小写。"""
    return _WS_RE.sub(" ", (text or "").strip().lower())


def bigrams(text: str) -> set[str]:
    """字符 bigram 集合(去空格后计算)。

    中文无天然词边界, 字符 bigram 是最稳的无依赖近似。长度 <2 时退化为
    单字符集合(避免空集导致 Jaccard 恒 0 而漏判)。
    """
    s = normalize_text(text).replace(" ", "")
    if not s:
        return set()
    if len(s) < 2:
        return {s}
    return {s[i : i + 2] for i in range(len(s) - 1)}


def jaccard(a: set[str], b: set[str]) -> float:
    """Jaccard 相似度。任一为空返回 0.0。"""
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


# 召回触发词: 用户出现这些词时, 大概率在引用历史 → 可用于日志观察与
# 前端提示(A-1 的 per_turn_enabled 目前默认开, 不靠此门控召回; 保留供
# 诊断与将来做"仅在引用历史时召回"的低成本模式)。
_RECALL_HINTS = frozenset(
    {
        "之前", "以前", "上次", "先前", "老规矩", "记得", "还记得", "说过",
        "我决定", "我的偏好", "我的习惯", "我是谁", "我的情况", "还记得吗",
    }
)


def extract_query_tokens(text: str, max_tokens: int = 24) -> list[str]:
    """从用户消息抽关键词(A-2, 确定性路径, 不调 LLM)。

    口径与 `tools/selector.py::_tokenize` **完全一致**(中文 2-gram + 英文
    单词): 复用项目既有分词约定, 不另造一套 —— 否则同一段文本在工具选择
    和记忆召回两处得到不同切分, 行为无法解释。

    为何中文用 2-gram 而非整句: 中文无空格, 整句作为一个 token 时子串
    匹配几乎必然不命中("我之前说的导师" 不等于记忆里的 "用户确定首选导师
    为曾松林")。2-gram 把长句拆成可匹配的短片段, 代价是引入少量噪声 ——
    由召回时的强/弱信号分离兜住。

    **配额分配(2026-10-11 实测修正)**: 英文与中文**各自**占一半配额。
    初版统一截断到前 N 个, 导致长 query 里英文单词(数量少但排在前面)
    把中文 2-gram 全部挤出 —— 实测第 1 轮有效召回 12 个 token 中中文仅剩
    6 个, 削弱了中文侧召回能力。

    诚实声明: 这是确定性匹配而非语义理解, 同义改写(导师 vs 指导老师)
    仍会漏召。这是刻意取舍: 零 LLM 调用、零额外延迟、零 token 成本。

    Args:
        text: 原始文本(通常为用户当轮消息)。
        max_tokens: 总 token 上限(英文/中文各约一半)。

    Returns:
        关键词列表(纯符号/单字符文本时为空)。
    """
    if not text:
        return []
    en: list[str] = []
    seen_en: set[str] = set()
    for w in re.findall(r"[a-z][a-z0-9_]{1,}", text.lower()):
        if w not in seen_en:
            seen_en.add(w)
            en.append(w)
    zh: list[str] = []
    seen_zh: set[str] = set()
    for seg in re.findall(r"[一-鿿]+", text):
        for i in range(len(seg) - 1):
            g = seg[i : i + 2]
            if g not in seen_zh:
                seen_zh.add(g)
                zh.append(g)
    if not en and not zh:
        return []
    en_cap = max(1, max_tokens // 2) if zh else max_tokens
    zh_cap = max_tokens - len(en[:en_cap]) if en else max_tokens
    return en[:en_cap] + zh[:max(0, zh_cap)]


def _is_strong_token(tok: str) -> bool:
    """判断 token 是否为"强信号"(专有名词类)。

    强信号 = 英文单词/标识符(含数字)。这类 token 在中文记忆里出现即为
    强证据(如文献名 puzzles / chinese / stock / market)。

    2026-10-11 生产实测依据: 第 1 轮有效召回的 6 个强信号全部命中;
    第 2 轮**误召回**("暂时不用继续"命中"使用频率暂时不高")强信号为 0 ——
    该噪声是纯中文 bigram 巧合, 只有靠强/弱信号分离才能拦住。
    """
    return bool(re.fullmatch(r"[a-z][a-z0-9_.\-]{1,}", tok))


# 中文弱信号所需的最小共现命中数, **随 query 有效 token 数缩放**。
# 依据实测(真实 PA 会话 + 历史 query 分布):
#   "我之前说的导师是哪位"      有效中文=1  ([导师])        -> 需 1 命中
#   "今晚电话联系,给我一份材料"   有效中文=14                  -> 需 2 命中
#   "暂时不用继续,再阅读消化"     剔除停用词后有效 token <3    -> 天然被拦
# 固定门槛二选一都会出错: 定 2 拦掉"导师"这类精准短查询,
# 定 1 放进"暂时"类噪声。故按有效 token 数分档。
_MIN_WEAK_HITS = 2


def _required_weak_hits(effective_tokens: int) -> int:
    """按 query 有效 token 数决定弱信号所需命中数(见上方常量注释)。"""
    return 1 if effective_tokens <= 2 else _MIN_WEAK_HITS

# 覆盖率门槛(强信号命中占比)。实测真实历史 query 分布:
#   >=0.30 基本真相关; 0.08~0.17 多为控制语/泛化句。
# 取 0.10: 宁可多召回让模型自己判断, 也不漏掉"看看原来记忆里..."这类
# 真实引用需求(实测该句覆盖率仅 0.083)。
_MIN_COVERAGE = 0.10


def has_recall_hint(text: str) -> bool:
    """用户消息是否含"引用历史"的触发词(A-1 触发条件判定)。"""
    return any(h in (text or "") for h in _RECALL_HINTS)


# 低区分度 bigram: 出现在几乎任何中文记忆里, 命中它们不构成"相关"证据。
# 用于 recall_for_turn 的覆盖率分母剔除, 避免噪声 token 稀释真实信号。
# 实测依据: "我之前说的导师是哪位" 抽出 9 个 token, 其中「我之」「前说」
# 「说的」「的导」「师是」这类片段与召回无关, 只有「导师」有区分度。
_LOW_INFO_BIGRAMS = frozenset(
    {
        # 代词/虚词组合(最高频噪声源)
        "我之", "之前", "前说", "说的", "的导", "师是", "是哪", "哪位",
        "这个", "那个", "这样", "那样", "什么", "怎么", "如何", "我们",
        "你们", "他们", "她们", "可以", "没有", "不是", "一个", "一下",
        "现在", "然后", "但是", "所以", "因为", "还是", "或者", "已经",
        "正在", "需要", "应该", "这些", "那些", "的话", "之后", "关于",
        "对于", "通过", "进行", "以及", "而且", "只是", "暂时", "时不",
        "不用", "用继", "继续", "根据", "据你", "你的", "的归", "归纳",
        "纳我", "我再", "来看", "看来", "起来", "出来", "下来", "上来",
        "如果", "那么", "于是", "一样", "一般", "一直", "一定", "可能",
        "必须", "自己", "本人", "咱们", "大家", "各位", "此外", "另外",
        "首先", "其次", "最后", "总之", "综上", "据此", "因此", "从而",
        "为何", "多少", "几个", "一次", "两次", "很多", "好多", "一些",
        "一点", "有点", "非常", "开始", "始阅", "准备", "备了", "帮我",
        "需要", "希望", "感觉", "觉得", "认为", "表示", "告诉", "请问",
        # 动作性泛用词(实测误召回样本补充)
        "再阅", "读消", "消化", "化一", "一下", "我来", "我要", "我想",
        "要不", "不多", "很多", "有些", "有些", "比较", "比较", "非常",
    }
)


# B-3: decision 替代标记。新表述含这些词**且**与旧条高度重叠才降级旧条 ——
# 单纯近义重复("用户决定X" vs "用户确定X")不算替代, 那是 B-1 合并的职责。
# 这一层区分是刻意的: 误降级会丢失仍有效的记忆, 代价高于漏降级。
_SUPERSEDE_MARKERS = (
    "改为", "改成", "换成", "不再", "不选择", "放弃", "取消", "作废",
    "其实", "修正", "纠正", "更正", "推翻", "改为不", "不再是", "已放弃",
)

# 蓝图 §4.2 提取 prompt 模板
# 0.5.0 M1: 增加场景归属判定(由模型判断每条记忆属于哪个场景,
# 避免全部落 global)。格式 [type@scope] content; 未标 scope 时按会话场景兜底。
EXTRACT_PROMPT_TEMPLATE = """请从以下对话中提取用户的关键信息,分类为:
1. preference: 用户偏好(语言、风格、工作习惯等)
2. fact: 事实信息(用户身份、项目背景、技术栈等)
3. todo: 待办事项(用户提到需要完成的任务)
4. decision: 已做出的决策(用户明确选择的方向)

每条记忆还需判定场景归属(scope):
- office = 工作与学习(子瞻): 文档处理、数据分析、网页研究、学习辅导
- data_analysis = 投资与理财(白圭): 行情、基金、宏观、财务分析
- frontend_design = 生活健康与美学设计(清和): 健康管理、美学设计、前端设计
- global = 全局通用(用户身份、跨场景偏好、协作规则、项目概况等所有场景都相关的信息)

仅提取明确出现的信息,不要推测。每条记忆格式:
[type@scope] content

对话历史:
{session_messages}

本会话此前已提取入库的记忆(勿重复输出, 只提取以下列表未覆盖的新信息):
{already_extracted}

输出:每行一条,空行分隔不同类型。"""


class MemoryManager:
    """蓝图 §4.2-§4.5 用户记忆管理核心类。

    Args:
        memories_repo: MemoriesRepo 实例。
        compress_adapter: 压缩模型适配器(复用 §3.11 compress_model)。
        react_events_insert: react_events 插入回调(可选,默认 None)。
        extract_interval_turns: 自动提取间隔轮次(默认 8)。
        inject_limit: 注入上限(默认 10)。
        inject_global_n: 全局常驻画像条数(默认 2, memory.inject_ratio.global)。
        eviction_max_active: 活跃记忆上限(默认 200)。
        eviction_min_importance: 淘汰重要性阈值(默认 0.3)。
        eviction_expire_days: 淘汰超期天数(默认 30)。
        archive_before_evict: 驱逐前巩固归档开关(默认 False, M3 打开)。
    """

    def __init__(
        self,
        memories_repo: MemoriesRepo,
        compress_adapter: Any | None = None,
        react_events_insert: Callable | None = None,
        extract_interval_turns: int = 8,
        inject_limit: int = 10,
        inject_global_n: int = 2,
        eviction_max_active: int = 200,
        eviction_min_importance: float = 0.3,
        eviction_expire_days: int = 30,
        archive_before_evict: bool = False,
        inject_diversity_cap: int = 0,
        inject_diversity_threshold: float = 0.55,
        recall_per_turn_limit: int = 3,
        merge_similarity_threshold: float = 0.0,
        todo_ttl_days: int = 0,
        supersede_threshold: float = 0.0,
    ) -> None:
        self._repo = memories_repo
        self._compress_adapter = compress_adapter
        self._react_events_insert = react_events_insert
        self.extract_interval_turns = extract_interval_turns
        self.inject_limit = inject_limit
        self.inject_global_n = inject_global_n
        self.eviction_max_active = eviction_max_active
        self.eviction_min_importance = eviction_min_importance
        self.eviction_expire_days = eviction_expire_days
        self.archive_before_evict = archive_before_evict
        # 2026-10-11 A/B 档: 全部默认关闭(0 = 不启用), 给值才生效
        self.inject_diversity_cap = inject_diversity_cap
        self.inject_diversity_threshold = inject_diversity_threshold
        self.recall_per_turn_limit = recall_per_turn_limit
        self.merge_similarity_threshold = merge_similarity_threshold
        self.todo_ttl_days = todo_ttl_days
        self.supersede_threshold = supersede_threshold

    # ── 提取 ──────────────────────────────────────────────────────────────

    async def maybe_extract(
        self,
        session_id: int,
        current_turn: int,
        scope: str | None = None,
    ) -> list[Memory] | None:
        """每 extract_interval_turns 轮触发提取(蓝图 §4.2 条件 1)。

        Args:
            session_id: 会话 ID。
            current_turn: 当前轮次(≥1)。
            scope: 0.5.0 M1 会话场景(locked_skill_name; None=global)。

        Returns:
            提取到的记忆列表(未触发时返回 None)。
        """
        if (
            current_turn > 0
            and current_turn % self.extract_interval_turns == 0
        ):
            return await self._extract_and_evict(session_id, current_turn, scope)
        return None

    async def on_session_end(
        self,
        session_id: int,
        current_turn: int,
        scope: str | None = None,
    ) -> list[Memory]:
        """会话结束触发提取(蓝图 §4.2 条件 2)。

        Args:
            session_id: 会话 ID。
            current_turn: 最后轮次。
            scope: 0.5.0 M1 会话场景(None=global)。

        Returns:
            提取到的记忆列表。
        """
        return await self._extract_and_evict(session_id, current_turn, scope)

    async def manual_extract(
        self,
        session_id: int,
        current_turn: int,
        scope: str | None = None,
    ) -> list[Memory]:
        """UI 手动触发提取(蓝图 §4.2 缺口补充)。

        Args:
            session_id: 会话 ID。
            current_turn: 当前轮次。
            scope: 0.5.0 M1 会话场景(None=global)。

        Returns:
            提取到的记忆列表。
        """
        return await self._extract_and_evict(session_id, current_turn, scope)

    # ── 2026-10-11 B-1/B-2/B-3: 写入期治理 ───────────────────────────────

    async def insert_with_merge(self, memory: Memory) -> dict[str, Any]:
        """B-1/B-2/B-3: 带去重与生命周期治理的写入入口。

        流程:
        1. **精确去重**: 完全相同内容已存在 → 不新增, 仅累加 access_count
           (生产库现存 8 组 20 行完全重复, 写入路径此前无任何去重)
        2. **语义合并**(merge_similarity_threshold > 0 时): 候选集中若有
           相似度 >= 阈值的记忆:
           - 新表述**更长** → 归档旧快照 + 替换 content(信息量不降)
           - 新表述**更短/相等** → 不换 content, 仅累加 access_count
           两种分支都是"信息单调不降", 最坏是漏合并, 不会误删
        3. **todo TTL**(todo_ttl_days > 0 时): 写入前淘汰过期 todo
        4. **decision 替代**(supersede_threshold > 0 时): 新 decision 含
           否定/替代标记且与旧条高度重叠 → 旧条降级归档

        Returns:
            {action: 'skipped_exact'|'merged_promote'|'merged_repeat'
                   |'superseded'|'inserted',
             'memory_id': int|None, 'merged': bool,
             'superseded_ids': [...]}
        """
        content = (memory.content or "").strip()
        if not content:
            return {"action": "skipped_exact", "memory_id": None,
                    "merged": False, "superseded_ids": []}
        scope = memory.scope if memory.scope in SCENE_KEYS else "global"

        # B-2: 过期 todo 先淘汰(归档后降级)
        if self.todo_ttl_days > 0:
            try:
                expired = await self._repo.deactivate_todo_expired(1, self.todo_ttl_days)
                if expired and self.archive_before_evict:
                    await self._repo.archive_memories(expired)
            except Exception:  # noqa: BLE001 - TTL 淘汰失败不阻断写入
                pass

        # 1) 精确去重(始终生效, 零风险: 完全相同内容不构成新信息)
        try:
            exact = await self._repo.find_by_exact_content(content, scope)
        except Exception:  # noqa: BLE001 - 去重查询失败则退化为直接插入
            exact = []
        if exact:
            for m in exact:
                if m.id is not None:
                    await self._repo.mark_repeat_access(m.id)
            return {"action": "skipped_exact", "memory_id": exact[0].id,
                    "merged": True, "superseded_ids": []}

        # 2) 语义合并(默认关闭)
        th = self.merge_similarity_threshold
        if th > 0:
            try:
                candidates = await self._repo.find_merge_candidates(content, scope)
            except Exception:  # noqa: BLE001
                candidates = []
            g_new = bigrams(content)
            best_sim, best_mem = 0.0, None
            for m in candidates:
                if (m.content or "").strip() == content:
                    continue
                s = jaccard(g_new, bigrams(m.content or ""))
                if s >= th and s > best_sim:
                    best_sim, best_mem = s, m
            if best_mem is not None and best_mem.id is not None:
                superseded_ids: list[int] = []
                # 3) decision 替代判定(默认关闭)
                if self.supersede_threshold > 0 and memory.type == "decision":
                    superseded_ids = await self._maybe_supersede(
                        content, memory, best_mem, best_sim
                    )
                if len(content) > len((best_mem.content or "").strip()):
                    # 新表述信息量更大 → 归档旧快照后替换
                    await self._repo.archive_memories([best_mem])
                    await self._repo.promote_content(
                        best_mem.id, content, memory.importance
                    )
                    return {"action": "merged_promote", "memory_id": best_mem.id,
                            "merged": True, "superseded_ids": superseded_ids}
                # 新表述不更长 → 保留原表述, 只强化活跃度
                await self._repo.mark_repeat_access(best_mem.id)
                return {"action": "merged_repeat", "memory_id": best_mem.id,
                        "merged": True, "superseded_ids": superseded_ids}

        new_id = await self._repo.insert(
            Memory(
                user_id=memory.user_id,
                type=memory.type,
                content=content,
                importance=memory.importance,
                source_session_id=memory.source_session_id,
                scope=scope,
            )
        )
        return {"action": "inserted", "memory_id": new_id, "merged": False,
                "superseded_ids": []}

    async def _maybe_supersede(
        self,
        new_content: str,
        new_memory: Memory,
        old_mem: Memory,
        sim: float,
    ) -> list[int]:
        """B-3: 判定新 decision 是否替代旧 decision, 成立则降级旧条。

        双重安全阀(缺一不可):
        ① 相似度 >= supersede_threshold(调用方已保证 >= merge 阈值, 此处再校一次)
        ② 新表述含**明确否定/替代标记** —— 单纯近义重复不降级
           (那由 B-1 合并处理, 避免把"同一决定的两种说法"误判为替代)

        Args:
            new_content: 新 decision 内容。
            new_memory: 待写入的 Memory。
            old_mem: 候选旧记忆。
            sim: 已算出的相似度。

        Returns:
            被降级的旧记忆 id 列表(空 = 未触发)。
        """
        if sim < self.supersede_threshold:
            return []
        if not any(mark in new_content for mark in _SUPERSEDE_MARKERS):
            return []
        if old_mem.id is None:
            return []
        try:
            await self._repo.deactivate_superseded([old_mem])
        except Exception:  # noqa: BLE001 - 降级失败不阻断写入
            return []
        return [old_mem.id]

    async def load_user_memories(
        self,
        user_id: int = 1,
        limit: int | None = None,
        scope: str | None = None,
    ) -> list[Memory]:
        """会话启动时调用,返回注入记忆(蓝图 §4.5)。

        0.5.0 M1 注入策略(用户 2026-08-08 确认):
        - 场景会话(scope ∈ SCENE_KEYS): 全局常驻"身份+核心偏好"画像
          (self.inject_global_n 条, 默认 2) + 场景记忆占余量
          (limit - inject_global_n, 默认 8);
        - 全局会话(scope=None/'global'): 全部注入 global 记忆(仍按
          inject_global_n 截断, 其余按需检索)。
        - 注入排序(0.5.0 M3 B4): importance × 时间衰减因子
          (1/(1+ln(1+days_since_access))) + 内容 hash 去重。

        Args:
            user_id: 用户 ID(单人场景固定为 1)。
            limit: 返回条数(默认 self.inject_limit)。
            scope: 会话场景技术标识(None/'global'=全局会话;
                   office/data_analysis/frontend_design=场景会话)。

        Returns:
            注入记忆列表(含 access 更新)。
        """
        limit = limit if limit is not None else self.inject_limit
        global_n = min(self.inject_global_n, max(1, limit // 2))
        scene_n = max(0, limit - global_n)

        # 2026-10-11 A-3 修正(生产验证发现的关键次序问题):
        # 原实现先 get_top_active(limit=scene_n) 按 importance 截断, 再做
        # 多样性裁剪 —— 但截断发生时高重复簇已经占满候选池, 裁剪只能"砍掉
        # 已入选的", 无法换入其他主题的条目。生产实测 office 场景: 裁剪
        # 前后 8 条完全相同, 两两相似度最高仅 0.333 —— **等于没生效**。
        # 正确次序: 取**超量**候选池 → 多样性筛选 → 再截断到配额。
        # 若裁剪后仍填不满配额(记忆库本身重复严重), **按实有数注入**,
        # 不用重复内容凑数 —— 8 条全唯一主题优于 8 条里 6 条同义重复。
        oversample = 5 if self.inject_diversity_cap > 0 else 1

        if scope in SCENE_KEYS:
            # 场景会话: 全局画像子集 + 场景记忆(配额 2:8)
            global_mems = await self._repo.get_global_core(
                user_id, limit=global_n * oversample
            )
            scene_mems = await self._repo.get_top_active(
                user_id,
                order_by="importance DESC, last_accessed_at DESC",
                limit=max(scene_n * oversample, scene_n),
                scope=scope,
            )
            memories = global_mems + scene_mems
        else:
            # 全局会话: 全局记忆(identity/偏好/项目概况)
            memories = await self._repo.get_top_active(
                user_id,
                order_by="importance DESC, last_accessed_at DESC",
                limit=limit * oversample,
                scope="global",
            )
        # 0.5.0 M3 B4: 注入排序(importance × 时间衰减) + 内容去重
        # 2026-10-11 A-3: 传入多样性约束(cap=0 时行为与升级前一致)
        memories = self._rank_memories(
            memories,
            diversity_cap=self.inject_diversity_cap,
            diversity_threshold=self.inject_diversity_threshold,
        )
        # 裁剪后再截断到配额(多样性筛选必须先于截断, 见上)
        memories = memories[:limit]
        if memories:
            await self._repo.batch_update_access(memories)
        return memories

    async def recall_for_turn(
        self,
        user_content: str,
        scope: str | None = None,
        limit: int | None = None,
    ) -> list[Memory]:
        """A-1: 每轮轻量召回(会话进行中按当前话题捞回相关记忆)。

        与 load_user_memories 的分工:
        - load_user_memories: **会话启动**一次性基线注入(全局画像 + 场景记忆)
        - recall_for_turn: **每轮**按当轮用户消息补充, 解决"会话中途话题
          漂移后开场记忆已不相关"的体感迟钝

        诚实声明: 确定性关键词匹配, **不是语义检索**。用词不一致会漏召
        (见 extract_query_tokens docstring)。刻意取舍: 零 LLM 调用、
        零额外延迟、零 token 成本。

        注意: 调用方应把结果放进 **Active Zone**(本方法不碰 Stable Zone),
        避免逐轮累积污染持久上下文。

        Args:
            user_content: 当轮用户消息原文。
            scope: 会话场景(None/'global' 时只查 global, 场景则 global+场景)。
            limit: 返回条数(默认 self.recall_per_turn_limit)。

        Returns:
            命中记忆列表(无命中或未启用时返回空列表)。
        """
        limit = limit if limit is not None else self.recall_per_turn_limit
        if limit <= 0:
            return []
        tokens = extract_query_tokens(user_content)
        if not tokens:
            return []
        scopes = ["global"]
        if scope in SCENE_KEYS:
            scopes.append(scope)
        try:
            candidates = await self._repo.get_top_by_scopes(
                user_id=1, scopes=scopes, limit=300
            )
        except Exception:  # noqa: BLE001 - 召回失败绝不阻断对话
            return []
        if not candidates:
            return []
        # ── 2026-10-11 生产实测修正: 强/弱信号分离 + 覆盖率门槛 ──
        # 初版按"命中 token 数 >= min_hits"判定, 噪声 bigram 会击穿:
        #   "暂时不用继续" 命中 PA 进化方向记忆里的"使用频率暂时不高" ——
        #   纯字符串巧合, 语义无关(实测第 2 轮误召回)。
        # 现改为:
        #   ① token 分强/弱: 英文单词(专有名词)=强信号; 中文 2-gram=弱信号
        #   ② 有强信号命中 → 放行(专有名词命中即为强证据)
        #   ③ 无强信号 → 弱信号需命中 >= _MIN_WEAK_HITS 个**不同** bigram
        #   ④ 再叠加覆盖率门槛 _MIN_COVERAGE
        strong = [t for t in tokens if _is_strong_token(t.lower())]
        weak = [t for t in tokens if not _is_strong_token(t.lower())]
        weak = [t for t in weak if t not in _LOW_INFO_BIGRAMS]
        # 剔除噪声后既无强信号也无有效中文 → 该 query 不含任何可召回信号
        # (典型: "暂时不用继续"这类纯控制语)。直接拒绝, 不做任何匹配。
        if not strong and not weak:
            return []
        now = datetime.now(timezone.utc)
        scored: list[tuple[float, int, float, Memory]] = []
        for m in candidates:
            content = (m.content or "").lower()
            s_hits = sum(1 for t in strong if t.lower() in content)
            w_hits = {t for t in weak if t.lower() in content}
            # 无强信号时, 需命中足够多的**不同**中文 bigram
            # (阈值随 query 有效 token 数缩放, 见 _required_weak_hits)
            if s_hits == 0 and len(w_hits) < _required_weak_hits(
                len(strong) + len(weak)
            ):
                continue
            denom = max(len(strong) + len(weak), 1)
            coverage = (s_hits + len(w_hits)) / denom
            if coverage < _MIN_COVERAGE:
                continue
            days = 0.0
            if m.last_accessed_at is not None:
                try:
                    days = max(
                        0.0, (now - m.last_accessed_at).total_seconds() / 86400.0
                    )
                except TypeError:
                    days = 0.0
            decay = 1.0 / (1.0 + math.log1p(days))
            # 强信号命中额外加权: 专有名词重合比中文 bigram 巧合可信得多
            score = float(m.importance) * decay * (1.0 + 0.5 * s_hits)
            scored.append((coverage, s_hits, score, m))
        if not scored:
            return []
        # 排序: 覆盖率 → 强信号命中数 → 加权分数
        scored.sort(key=lambda t: (t[0], t[1], t[2]), reverse=True)
        picked = [m for _, _, _, m in scored]
        # 多样性同样适用于每轮召回: 否则一次召回仍可能全是同一旧决策的变体
        if self.inject_diversity_cap > 0:
            picked = self._apply_diversity(
                picked,
                cap=self.inject_diversity_cap,
                threshold=self.inject_diversity_threshold,
            )
        picked = picked[:limit]
        if picked:
            try:
                await self._repo.batch_update_access(picked)
            except Exception:  # noqa: BLE001 - 访问计数失败不影响召回结果
                pass
        return picked

    @staticmethod
    def _rank_memories(
        memories: list[Memory],
        now: datetime | None = None,
        diversity_cap: int = 0,
        diversity_threshold: float = 0.55,
    ) -> list[Memory]:
        """0.5.0 M3 B4: 注入排序 = importance × 时间衰减 + 内容 hash 去重。

        衰减因子: 1 / (1 + ln(1 + days_since_last_access)), 3 天内访问
        衰减 <10%, 30 天 ~35%, 180 天 ~55%。同内容(归一化 hash)只留一条
        (importance 高的优先)。

        2026-10-11 A-3: 新增多样性约束(diversity_cap > 0 时生效)——
        同一语义簇(字符 bigram Jaccard >= diversity_threshold)最多保留
        diversity_cap 条, 解决"8 条注入槽位被同一旧决策的 6 种表述吃满"。
        diversity_cap=0 时行为与升级前**逐条一致**(零回归)。

        簇内保留规则: 按 importance × 衰减 分数降序取前 cap 条, 保证留下的
        仍是最相关的表述。

        Args:
            memories: 待排序记忆列表。
            now: 当前时间(测试可注入)。
            diversity_cap: 同语义簇上限, 0=关闭多样性约束(默认)。
            diversity_threshold: 语义簇判定阈值(字符 bigram Jaccard)。

        Returns:
            排序去重(可选多样性裁剪)后的记忆列表。
        """
        if not memories:
            return []
        now = now or datetime.now(timezone.utc)
        best: dict[str, tuple[float, Memory]] = {}
        for m in memories:
            # 内容归一化(去空白/小写)后 hash 去重: 同内容只保留 importance×衰减 最高者
            key = hashlib.md5(
                (" ".join((m.content or "").lower().split()))
                .encode("utf-8")
            ).hexdigest()
            days = 0.0
            if m.last_accessed_at is not None:
                try:
                    days = max(0.0, (now - m.last_accessed_at).total_seconds() / 86400.0)
                except TypeError:  # 时区不一致等防御
                    days = 0.0
            decay = 1.0 / (1.0 + math.log1p(days))
            score = float(m.importance) * decay
            if key not in best or score > best[key][0]:
                best[key] = (score, m)
        ranked = sorted(best.values(), key=lambda t: t[0], reverse=True)
        ordered = [m for _, m in ranked]
        if diversity_cap <= 0:
            return ordered
        return MemoryManager._apply_diversity(
            ordered, cap=diversity_cap, threshold=diversity_threshold
        )

    @staticmethod
    def _apply_diversity(
        ordered: list[Memory],
        cap: int,
        threshold: float,
    ) -> list[Memory]:
        """A-3: 语义簇多样性裁剪(输入须已按分数降序)。

        **先聚类, 再限流** —— 这是 2026-10-11 实测修正的关键设计。
        最初实现是"逐条与已保留条目比对"的单遍贪心, 实测在生产真实簇上
        失效: 同簇内两两相似度分布很宽(曾松林簇 0.353~0.667), 贪心只与
        "已保留的第一条"比, 链式簇(相似度逐跳衰减)会被打散成多个簇,
        cap 完全不起作用。

        改为: 先用**并查集**做传递闭包聚类(相似度 >= threshold 即同簇,
        A~B 且 B~C 则 A/B/C 同簇), 再对每个簇按分数降序保留前 cap 条。
        这样同簇的判定不依赖遍历顺序, 结果唯一且稳定。

        复杂度 O(n²) bigram 比对; n ≤ 200(活跃记忆量级), 实测 <20ms。
        不做重排 —— 被裁掉的记忆仍留在候选池, 只是不进本次注入。

        Args:
            ordered: 按 importance×衰减 分数降序的记忆列表。
            cap: 同簇上限。
            threshold: 相似度阈值。

        Returns:
            裁剪后的记忆列表(保持分数降序)。
        """
        if cap <= 0 or len(ordered) <= 1:
            return list(ordered)
        n = len(ordered)
        grams = [bigrams(m.content or "") for m in ordered]
        parent = list(range(n))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i in range(n):
            for j in range(i + 1, n):
                if jaccard(grams[i], grams[j]) >= threshold:
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        parent[ri] = rj
        # 每簇计数, 按分数降序(ordered 已降序)逐条限流
        counts: dict[int, int] = {}
        kept: list[Memory] = []
        for idx, m in enumerate(ordered):
            root = find(idx)
            c = counts.get(root, 0)
            if c < cap:
                kept.append(m)
                counts[root] = c + 1
        return kept

    @staticmethod
    def format_memories_for_stable(
        memories: list[Memory], max_item_chars: int | None = None
    ) -> str:
        """格式化记忆为 Stable Zone 文本(蓝图 §4.5)。

        Args:
            memories: 记忆列表。
            max_item_chars: 方向三: 单条记忆最大字符数(超出截断, None 不截)。

        Returns:
            格式化文本。
        """
        lines = ["[User Memories]"]
        for m in memories:
            content = m.content
            if max_item_chars and len(content) > max_item_chars:
                content = content[:max_item_chars] + "…"
            # 0.5.0 M1: 场景记忆标注 scope(显示层子瞻/白圭/清和, 全局不标)
            tag = ""
            if m.scope in SCENE_KEYS:
                tag = f"@{m.scope}"
            lines.append(f"[{m.type}{tag}] {content}")
        return "\n".join(lines)

    # ── 淘汰 ──────────────────────────────────────────────────────────────

    async def evict_memories(self, user_id: int = 1) -> int:
        """执行记忆淘汰(蓝图 §4.4)。

        条件 1: 超过上限,按 importance 升序淘汰最低的。
        条件 2: 低重要性 + 长期未访问,标记 inactive。

        0.5.0 M3 B3: archive_before_evict=True 时, 驱逐前先巩固归档
        (原内容 1 行摘要入 user_memories_archive, 再 deactivate) ——
        缓解"提取即压缩"不可逆损失; 归档不参与注入, 可 search 召回。

        Args:
            user_id: 用户 ID。

        Returns:
            本次淘汰的记忆数。
        """
        total = 0
        active = await self._repo.count_active(user_id)
        evicted_mems: list[Memory] = []
        if active > self.eviction_max_active:
            excess = active - self.eviction_max_active
            evicted_mems += await self._repo.deactivate_lowest(user_id, excess)

        # 2026-10-26 A3: todo 生命周期 —— 写入路径(insert_with_merge)只在
        # 有新记忆时触发; 长期无写入的会话靠此处周期点兜底清理过期 todo
        # (todo 无完成态标记, 14 天未被访问基本等于已失效, 常驻只会
        # 挤占 320 条容量并参与注入竞争)。
        if self.todo_ttl_days > 0:
            try:
                evicted_mems += await self._repo.deactivate_todo_expired(
                    user_id, self.todo_ttl_days
                )
            except Exception:  # noqa: BLE001 - TTL 淘汰失败不影响淘汰主流程
                pass

        cutoff = datetime.now(timezone.utc) - timedelta(
            days=self.eviction_expire_days
        )
        evicted_mems += await self._repo.deactivate_expired(
            user_id,
            min_importance=self.eviction_min_importance,
            cutoff=cutoff,
        )

        if evicted_mems and self.archive_before_evict:
            try:
                # 无压缩模型时降级截断摘要(_default_summary), 不静默失败
                await self._repo.archive_memories(evicted_mems)
            except Exception:  # noqa: BLE001 - 归档失败不影响淘汰主流程
                pass
        total += len(evicted_mems)
        return total

    # ── 0.5.0 M3 B1: 画像聚合 ───────────────────────────────────────────

    async def aggregate_profile(
        self,
        user_id: int = 1,
        refresh_interval_hours: float = 24.0,
    ) -> dict | None:
        """0.5.0 M3 B1: 全局偏好记忆 → 用户画像聚合。

        将 global scope 的 preference/correction 记忆按内容聚类, 生成/更新
        user_profile 表(单一事实源)。画像字段:
        - collaboration_prefs: 协作偏好(高频关键词聚合摘要)
        - common_tools: 常用工具/技术栈
        - communication_style: 沟通风格(结论先行/简洁/中文等)

        聚合算法(轻量, 无 LLM 依赖): 取 global 高 importance 偏好记忆
        拼接摘要, 按关键词分桶(协作/工具/风格), 超长截断。correction 记忆
        高价值优先纳入。

        Args:
            user_id: 用户 ID。
            refresh_interval_hours: 刷新间隔(距上次更新 < 该值则跳过, 默认 24h)。

        Returns:
            更新后的画像 dict(无可聚合记忆时返回 None)。
        """
        profile = await self._repo.get_profile(user_id)
        if profile and profile.get("updated_at"):
            try:
                last = profile["updated_at"]
                age_h = (datetime.now(timezone.utc) - last).total_seconds() / 3600.0
                if age_h < refresh_interval_hours:
                    return profile  # 未到刷新周期, 复用现有画像
            except TypeError:
                pass
        # 聚合素材: global preference(高价值优先) + correction
        mems = await self._repo.get_top_active(
            user_id,
            order_by="importance DESC, last_accessed_at DESC",
            limit=50,
            scope="global",
        )
        prefs = [m for m in mems if m.type in ("preference", "correction")]
        if not prefs:
            return None
        # 关键词分桶(计数制: 每桶统计命中关键词数, 取最高分桶, 避免
        # "习惯用 python"同时命中 collab"习惯"与 tools"用"的歧义)
        collab_kw = ("协作", "偏好", "习惯", "喜欢", "希望", "不要", "避免", "注释", "命名", "优先")
        tool_kw = ("python", "pandas", "excel", "vscode", "git", "linux", "node",
                   "postgres", "docker", "react", "工具", "mcp")
        style_kw = ("简洁", "结论先行", "详细", "中文", "英文", "结构化", "口语", "严谨")
        collab, tools, style = [], [], []
        for m in prefs:
            c = (m.content or "").strip()
            if not c:
                continue
            hit = c[:60] + ("…" if len(c) > 60 else "")
            scores = {
                "collab": sum(1 for k in collab_kw if k in c),
                "tools": sum(1 for k in tool_kw if k in c),
                "style": sum(1 for k in style_kw if k in c),
            }
            # 平局时按 style > tools > collab 优先级(风格/工具描述更具体)
            best = max(scores, key=lambda k: (scores[k], {"style": 2, "tools": 1, "collab": 0}[k]))
            if scores[best] == 0:
                best = "collab"  # 未命中任何桶的归协作偏好
            (collab if best == "collab" else tools if best == "tools" else style).append(hit)
        def _join(items: list[str], cap: int = 400) -> str:
            return "；".join(dict.fromkeys(items))[:cap]

        new_profile = {
            "name": profile.get("name") if profile else None,
            "collaboration_prefs": _join(collab),
            "common_tools": _join(tools),
            "communication_style": _join(style),
            "ongoing_projects": (
                profile.get("ongoing_projects") if profile else []
            ),
        }
        await self._repo.upsert_profile(new_profile, user_id)
        return new_profile

    # ── 0.5.0 M3 B4: 注入画像常驻 ───────────────────────────────────────

    @staticmethod
    def format_profile_for_stable(profile: dict | None) -> str | None:
        """0.5.0 M3 B1: 画像格式化为 Stable Zone 文本(常驻头部)。

        Returns:
            画像文本(无可展示字段时返回 None)。
        """
        if not profile:
            return None
        parts = []
        if profile.get("collaboration_prefs"):
            parts.append(f"协作偏好: {profile['collaboration_prefs']}")
        if profile.get("common_tools"):
            parts.append(f"常用工具: {profile['common_tools']}")
        if profile.get("communication_style"):
            parts.append(f"沟通风格: {profile['communication_style']}")
        if not parts:
            return None
        return "[User Profile]\n" + "\n".join(parts)

    # ── 内部 ──────────────────────────────────────────────────────────────

    async def _extract_and_evict(
        self, session_id: int, current_turn: int, scope: str | None = None
    ) -> list[Memory]:
        """提取记忆 + 淘汰 + 记录事件(蓝图 §4.2/§4.4)。

        Args:
            session_id: 会话 ID。
            current_turn: 当前轮次。
            scope: 0.5.0 M1 会话场景(locked_skill_name; None=global)。
        """
        memories = await self._extract_memories(session_id, current_turn, scope)
        evicted = await self.evict_memories()
        if self._react_events_insert:
            # 2026-08-19(修复): 不传 conn —— react_events_insert 由外部注入
            # 已绑定连接的 callable(main.py 用 partial(insert_react_event, conn)),
            # 调用签名 (session_id, turn, event_type, payload)。此前 main.py
            # 误传裸模块函数 insert_react_event(需 conn 首参) → TypeError
            # "missing 1 required positional argument: 'conn'" → turn_end 后
            # 记忆提取阶段崩溃, 误报 user_message_failed(任务已完成)。
            await self._react_events_insert(
                session_id=session_id,
                turn=current_turn,
                event_type="memory_extracted",
                payload={
                    "count": len(memories),
                    "types": [m.type for m in memories],
                    "scopes": [m.scope for m in memories],
                    "evicted": evicted,
                },
            )
            # §4.4 [MVP]: 淘汰事件单独记录(评估回放需要区分提取/淘汰)
            if evicted > 0:
                await self._react_events_insert(
                    session_id=session_id,
                    turn=current_turn,
                    event_type="memory_evicted",
                    payload={"count": evicted},
                )
        return memories

    async def _extract_memories(
        self,
        session_id: int,
        current_turn: int,
        scope: str | None = None,
    ) -> list[Memory]:
        """LLM 摘要提取记忆(蓝图 §4.2)。

        0.5.0 M1: 提取结果按会话场景打标 —— 模型输出的 [type@scope] 优先,
        未标注的按会话场景兜底(会话锁定场景 → 该场景; 否则 global)。

        Args:
            session_id: 会话 ID。
            current_turn: 当前轮次。
            scope: 会话场景(locked_skill_name; None=global)。

        Returns:
            提取并入库的记忆列表。
        """
        if not self._compress_adapter:
            return []
        # 2026-09-07(S4 修复): 接入真实对话历史 —— 此前用占位符
        # "[session_id=X, turn=Y]" 冒充历史, LLM 无料可提取, 自动提取
        # 管线全场景空转(生产全库仅触发 3 次、产出 1 条泛化记忆,
        # office 106 会话 0 记忆的根因之一)。
        session_messages = await self._load_dialogue_window(
            session_id, current_turn
        )
        # 2026-10-26 A2: 已提取边界 —— 同一会话前几次提取的产出回填进
        # prompt, 要求只提增量。语义近重复(改写措辞)能绕过 B-1 的 0.70
        # 字面阈值, 只能在源头用"已提取清单"约束。
        already_extracted = await self._load_extracted_boundary(session_id)
        prompt = EXTRACT_PROMPT_TEMPLATE.format(
            session_messages=session_messages,
            already_extracted=already_extracted,
        )
        result = await self._compress_adapter.chat(
            messages=[{"role": "user", "content": prompt}], tools=[]
        )
        parsed = self._parse_extracted(result.content, session_id, scope)
        if not parsed:
            return []
        merged_count = 0
        superseded_total = 0
        for m in parsed:
            try:
                outcome = await self.insert_with_merge(m)
            except Exception:  # noqa: BLE001 - 单条写入失败不阻断其余条目
                continue
            if outcome.get("merged"):
                merged_count += 1
            superseded_total += len(outcome.get("superseded_ids") or [])
        if self._react_events_insert and (merged_count or superseded_total):
            # 合并/降级事件口径: 供观察窗统计合并命中率
            await self._react_events_insert(
                session_id=session_id,
                turn=current_turn,
                event_type="memory_extracted",
                payload={
                    "source": "merge_governance",
                    "parsed": len(parsed),
                    "merged": merged_count,
                    "superseded": superseded_total,
                    "merge_similarity_threshold": self.merge_similarity_threshold,
                },
            )
        return parsed

    async def maybe_extract_from_correction(
        self,
        original: str,
        corrected: str,
        user_id: int = 1,
        scope: str | None = None,
    ) -> list[Memory]:
        """阶段三批次3(T3.4, 调研 round2 §4.4.1): 用户纠正沉淀。

        用户对生成结果明确纠正/编辑后重发时触发:
        1. 有 compress_adapter → LLM 定向提取纠正要点(压缩模型通道);
        2. 提取内容封装为 correction 类型记忆(importance 0.9 高价值);
        3. 无 adapter → 降级启发式(差异文本摘要), 不静默失败。

        0.5.0 M1: correction 记忆继承会话场景(scope, None=global)。

        Returns:
            沉淀的记忆列表(未触发/失败 → 空列表)。
        """
        if not original or not corrected or original == corrected:
            return []
        memory: Memory
        if self._compress_adapter:
            try:
                prompt = (
                    "用户对 Agent 的回答进行了纠正。请提取一条简明经验"
                    "（≤80 字，面向未来同类任务），说明用户偏好或正确做法。\n"
                    f"【用户原始表达/Agent 回答】{original[:800]}\n"
                    f"【用户纠正后内容】{corrected[:800]}\n"
                    "输出格式: 仅一行经验文本，不要任何前缀。"
                )
                result = await self._compress_adapter.chat(
                    messages=[{"role": "user", "content": prompt}], tools=[]
                )
                content = (result.content or "").strip()
                if not content:
                    return []
            except Exception:  # noqa: BLE001 - LLM 提取失败降级启发式
                content = ""
        else:
            content = ""
        if not content:
            # 启发式降级: 差异文本首 120 字
            content = f"用户纠正: {corrected[:120]}（原: {original[:80]}）"
        memory = Memory(
            type="correction",
            content=content,
            importance=TYPE_IMPORTANCE_MAP.get("correction", 0.9),
            scope=scope if scope in SCENE_KEYS else "global",
        )
        inserted = await self._repo.insert(memory)
        memory.id = inserted
        if self._react_events_insert is not None:
            try:
                # 2026-08-19(修复): 去掉 conn 位置参数 —— react_events_insert
                # 由外部注入 partial(insert_react_event, conn), 与上方
                # _extract_and_evict 调用签名统一 (session_id, turn, ...)。
                await self._react_events_insert(
                    session_id=0,
                    turn=0,
                    event_type="memory_extracted",
                    payload={
                        "source": "correction",
                        "memory_id": inserted,
                        "type": "correction",
                    },
                )
            except Exception:  # noqa: BLE001
                pass
        return [memory]

    async def _load_extracted_boundary(self, session_id: int) -> str:
        """构造"已提取边界"文本, 注入提取 prompt 防重复提取(2026-10-26 A2)。

        条数上限 15、每条截 80 字(总 ≤1200 字, 约 1k token) —— 提取是
        低频调用, 这点成本换取"不重复落库"是划算的; 超过上限的旧条目
        信息通常已被新条目覆盖。

        repo 缺该方法(旧版本 / 测试 mock)或查询失败 → 降级为占位说明,
        提取主流程不受影响。

        Args:
            session_id: 会话 ID。

        Returns:
            已提取条目文本(每行 "- content"), 或占位说明。
        """
        empty = "（本会话此前无提取记录）"
        try:
            contents = await self._repo.get_session_extracted_contents(
                session_id
            )
        except Exception:  # noqa: BLE001 - 边界读取失败不阻断提取
            return empty
        lines: list[str] = []
        for c in contents or []:
            text = " ".join((c or "").split())[:80]
            if text:
                lines.append(f"- {text}")
        return "\n".join(lines) if lines else empty

    async def _load_dialogue_window(
        self,
        session_id: int,
        current_turn: int,
        max_messages: int = 16,
        max_chars: int = 4000,
        per_msg_chars: int = 300,
    ) -> str:
        """加载会话最近对话窗口, 格式化为提取 prompt 的历史文本。

        单条截断 per_msg_chars, 总量封顶 max_chars(超出从最早的消息
        开始丢弃); 无历史时返回占位说明(防御: 新会话/消息缺失场景)。

        Args:
            session_id: 会话 ID。
            current_turn: 当前轮次(仅用于占位文本)。
            max_messages: 最大消息条数。
            max_chars: 历史文本总字符上限。
            per_msg_chars: 单条消息字符上限。

        Returns:
            对话历史文本。
        """
        try:
            dialogue = await self._repo.get_recent_dialogue(
                session_id, limit=max_messages
            )
        except Exception:  # noqa: BLE001 - 历史读取失败不阻断提取
            dialogue = []
        if not dialogue:
            return (
                f"[session_id={session_id}, turn={current_turn}]"
                "(无可用对话历史)"
            )
        lines: list[str] = []
        total = 0
        for m in dialogue:
            role = "用户" if m["role"] == "user" else "助手"
            text = " ".join((m["content"] or "").split())[:per_msg_chars]
            if not text:
                continue
            line = f"{role}: {text}"
            if total + len(line) > max_chars:
                break
            lines.append(line)
            total += len(line)
        return "\n".join(lines) if lines else "(无可用对话历史)"

    @staticmethod
    def _parse_extracted(
        text: str,
        source_session_id: int,
        scope: str | None = None,
    ) -> list[Memory]:
        """解析 LLM 输出的 [type@scope] content 格式(蓝图 §4.2 解析规则)。

        0.5.0 M1: 支持 [type@scope] 显式归属; 未标注 scope 时按会话场景
        兜底(scope 参数); 仍缺失则 global。

        Args:
            text: LLM 输出文本。
            source_session_id: 来源会话 ID。
            scope: 会话场景(兜底用, None=global)。

        Returns:
            Memory 列表。
        """
        fallback_scope = scope if scope in SCENE_KEYS else "global"
        memories: list[Memory] = []
        for line in text.strip().split("\n"):
            line = line.strip()
            if not line:
                continue
            if line.startswith("[") and "]" in line:
                close = line.index("]")
                type_str = line[1:close].strip().lower()
                content = line[close + 1 :].strip()
                # [type@scope] 双段解析
                mem_scope = fallback_scope
                if "@" in type_str:
                    t, _, s = type_str.partition("@")
                    type_str = t.strip()
                    s = s.strip()
                    if s in SCENE_KEYS or s == "global":
                        mem_scope = s
                if type_str in MEMORY_TYPES:
                    importance = TYPE_IMPORTANCE_MAP.get(type_str, 0.5)
                    memories.append(
                        Memory(
                            type=type_str,
                            content=content,
                            importance=importance,
                            source_session_id=source_session_id,
                            scope=mem_scope,
                        )
                    )
                # 未匹配的行丢弃(蓝图 §4.2: type 不在枚举内的丢弃并日志告警)
        return memories