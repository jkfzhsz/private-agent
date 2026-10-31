"""2026-10-11 记忆召回升级(A/B 档)测试。

设计文档: docs/next-phase-plan-2026-10-11-memory-recall-upgrade.md

三条不可让步的约定(逐条被测):
1. **零回归**: 所有新机制默认关闭时, 行为与升级前逐条一致
2. **信息单调不降**: 合并只会让信息变多或不变, 最坏是漏合并, 绝不误删
3. **诚实性**: 确定性匹配的局限必须如实暴露, 不假装语义理解
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from private_agent.memory.manager import (
    MemoryManager,
    bigrams,
    extract_query_tokens,
    has_recall_hint,
    jaccard,
)
from private_agent.memory.memories_repo import Memory


# ── 文本相似度工具 ────────────────────────────────────────────────────────

class TestSimilarityPrimitives:
    def test_jaccard_identical_is_one(self):
        assert jaccard(bigrams("用户确定首选导师为曾松林"),
                       bigrams("用户确定首选导师为曾松林")) == 1.0

    def test_jaccard_empty_is_zero(self):
        assert jaccard(set(), bigrams("任意")) == 0.0
        assert jaccard(bigrams(""), bigrams("")) == 0.0

    def test_short_text_degrades_to_single_char(self):
        """长度 <2 时退化为单字符集合, 避免空集导致恒 0 漏判。"""
        assert bigrams("好") == {"好"}
        assert bigrams("") == set()

    def test_real_calibration_case(self):
        """校准时核验过的真实样本: sim=0.667。"""
        s = jaccard(
            bigrams("用户确定了首选导师为曾松林老师"),
            bigrams("用户确定首选导师为曾松林"),
        )
        assert 0.6 < s < 0.72


class TestQueryTokens:
    def test_chinese_bigram_split(self):
        """中文必须切 2-gram: 整句 token 在子串匹配下几乎必然不命中。"""
        tokens = extract_query_tokens("我之前说的导师和论文方向,现在怎么样了?")
        assert "导师" in tokens
        assert "论文" in tokens
        assert "现在" in tokens

    def test_english_word_kept(self):
        tokens = extract_query_tokens("帮我 review 一下这个 React 组件")
        assert "review" in tokens
        assert "react" in tokens

    def test_empty_and_symbol_only(self):
        assert extract_query_tokens("") == []
        assert extract_query_tokens("???!!!") == []

    def test_recall_hint_detection(self):
        assert has_recall_hint("我之前说的那个")
        assert has_recall_hint("还记得我的偏好吗")
        assert not has_recall_hint("今天天气不错")


# ── A-3 注入多样性约束 ───────────────────────────────────────────────────

def _mk(content: str, importance: float = 0.9, days: float = 0.0) -> Memory:
    now = datetime.now(timezone.utc)
    return Memory(
        id=None, type="decision", content=content, importance=importance,
        last_accessed_at=now - timedelta(days=days),
    )


class TestDiversityConstraint:
    """核心验收: 同一语义簇最多 2 条 —— 直接治"8 条槽位被 1 个旧决策吃满"。"""

    def _zeng_cluster(self) -> list[Memory]:
        """生产库真实同簇样本(见设计文档 §一 注入实证)。"""
        return [
            _mk("用户确定首选导师为曾松林"),
            _mk("用户确定了首选导师为曾松林老师"),
            _mk("确定首选导师：曾松林"),
            _mk("用户已确定曾松林为首选导师"),
            _mk("首选导师为曾松林"),
        ]

    def test_cluster_capped_at_2(self):
        ranked = MemoryManager._rank_memories(
            self._zeng_cluster(), diversity_cap=2, diversity_threshold=0.40
        )
        assert len(ranked) == 2, "同簇 5 条必须压到 2 条"

    def test_cap_disabled_is_zero_regression(self):
        """cap=0 时输出必须与升级前逐条一致(不做任何裁剪)。"""
        mems = self._zeng_cluster()
        legacy = MemoryManager._rank_memories(mems)
        with_cap = MemoryManager._rank_memories(
            mems, diversity_cap=0, diversity_threshold=0.40
        )
        assert [m.content for m in legacy] == [m.content for m in with_cap]
        assert len(legacy) == 5

    def test_different_topics_survive(self):
        """多样性裁剪不能误伤不同主题的记忆。"""
        mems = [
            _mk("用户确定首选导师为曾松林"),
            _mk("用户确定首选导师为曾松林老师"),
            _mk("用户决定彻底清理 toolsAssembly 相关死代码"),
            _mk("用户要求交付形态为报告加 PPT 双份"),
            _mk("用户确认覆盖全口径统计"),
        ]
        ranked = MemoryManager._rank_memories(
            mems, diversity_cap=2, diversity_threshold=0.40
        )
        contents = [m.content for m in ranked]
        assert "用户决定彻底清理 toolsAssembly 相关死代码" in contents
        assert "用户确认覆盖全口径统计" in contents

    def test_diversity_preserves_original_order(self):
        """裁剪只做限流, 不重排 —— 分数最高的必须留下。"""
        ranked = MemoryManager._rank_memories(
            self._zeng_cluster(), diversity_cap=2, diversity_threshold=0.40
        )
        assert ranked[0].content == "用户确定首选导师为曾松林"

    def test_threshold_zero_keeps_everything_distinct(self):
        """阈值极高时视为无同簇, 全部保留(验证参数真实生效)。"""
        ranked = MemoryManager._rank_memories(
            self._zeng_cluster(), diversity_cap=2, diversity_threshold=1.01
        )
        assert len(ranked) == 5


class TestDiversityBeforeTruncation:
    """回归: 多样性筛选必须**先于**配额截断。

    2026-10-11 生产验证发现的关键次序缺陷 —— 原实现先
    get_top_active(limit=N) 按 importance 截断, 再做多样性裁剪。截断时
    高重复簇已占满候选池, 裁剪只能砍掉已入选的, 无法换入其他主题。
    生产实测 office 场景: 裁剪前后 8 条完全相同, 最大相似度仅 0.333,
    等于没生效。修复: 超量取池(oversample) → 筛选 → 截断。
    """

    class _OversampleRepo:
        def __init__(self, pool):
            self._pool = pool
            self.limits: list[int] = []

        async def get_global_core(self, user_id=1, limit=2):
            return self._pool[:limit]

        async def get_top_active(self, user_id=1, order_by="", limit=10,
                                 scope=None):
            self.limits.append(limit)
            return self._pool[:limit]

        async def batch_update_access(self, memories):
            pass

    def test_oversample_pool_then_truncate(self):
        # 前 5 条是同一决策的近义变体, 后 5 条是完全不同的主题
        dup_cluster = [
            "用户选择执行B方案",
            "用户选择执行方案B",
            "用户决定执行方案B",
            "用户选择执行B",
            "执行B方案",
        ]
        distinct = [
            "用户确认覆盖全口径统计",
            "用户确定首选导师为曾松林",
            "用户要求交付Word格式材料",
            "用户确认覆盖中口径数据",
            "用户决定暂不接入Jev模型",
        ]
        pool = [
            Memory(id=i + 1, type="decision", content=c, importance=0.9,
                   scope="global")
            for i, c in enumerate(dup_cluster + distinct)
        ]
        repo = self._OversampleRepo(pool)
        mgr = MemoryManager(
            memories_repo=repo,
            inject_global_n=0,
            inject_limit=5,
            inject_diversity_cap=2,
            inject_diversity_threshold=0.40,
        )
        picked = _run(mgr.load_user_memories(scope="global"))

        # 关键断言: 截断取的超量池必须大于配额(否则等于没修)
        assert repo.limits and repo.limits[0] > 5, (
            f"应超量取池, 实际 limit={repo.limits}"
        )
        # 且结果里不能全是同簇 —— 必须换入了 distinct 主题
        contents = [m.content for m in picked]
        assert len(picked) <= 5
        assert any(c in contents for c in distinct), (
            f"多样性筛选后应换入其他主题, 实际={contents}"
        )
        dup_kept = sum(1 for c in contents if c in dup_cluster)
        assert dup_kept <= 2, f"同簇最多 2 条, 实际 {dup_kept}"

    def test_undersampled_when_library_truly_deduplicated(self):
        """记忆库本身重复严重时, 按实有数注入, 不用重复内容凑数。"""
        pool = [
            Memory(id=i + 1, type="decision",
                   content=f"用户选择执行B方案{'变体' * i}", importance=0.9,
                   scope="global")
            for i in range(1, 9)
        ]
        repo = self._OversampleRepo(pool)
        mgr = MemoryManager(
            memories_repo=repo, inject_global_n=0, inject_limit=8,
            inject_diversity_cap=2, inject_diversity_threshold=0.40,
        )
        picked = _run(mgr.load_user_memories(scope="global"))
        assert len(picked) <= 2, "全是同簇时宁可少注入, 也不凑数"


class TestStrongWeakSignalGate:
    """2026-10-11 生产复查新增: 强/弱信号分离。

    生产实测缺陷: 用户说"暂时不用继续"时, 召回了 PA 代码方向的记忆 ——
    命中的是记忆原文里的"使用频率**暂时**不高"。纯中文 2-gram 的字符串
    巧合, 语义无关。固定 min_hits 门槛无法拦截(噪声 bigram 也会命中)。

    修法: token 分强/弱
      - 强信号 = 英文单词(专有名词) → 命中即强证据
      - 弱信号 = 中文 2-gram → 需命中 >= _MIN_WEAK_HITS 个**不同** bigram
    """

    class _Repo:
        def __init__(self, mems):
            self._mems = mems

        async def get_top_by_scopes(self, user_id=1, scopes=None, limit=300):
            allowed = set(scopes or ["global"])
            return [m for m in self._mems if m.scope in allowed]

        async def batch_update_access(self, memories):
            pass

    def test_pure_control_utterance_recalls_nothing(self):
        """真实误召回: "暂时不用继续" 不应召回任何记忆。"""
        mems = [
            Memory(id=15, type="fact", scope="global",
                   content="【PA进化方向】PA 的代码维护工作不是低频任务,只是目前"
                           "还在强化中、使用频率暂时不高。今后 PA 要肩负持续迭代"
                           "进化的责任"),
        ]
        mgr = MemoryManager(memories_repo=self._Repo(mems), recall_per_turn_limit=3)
        assert _run(mgr.recall_for_turn("暂时不用继续，根据你的归纳我再阅读消化一下")) == []

    def test_proper_noun_recalls(self):
        """真实有效召回: 英文文献名命中必须放行。"""
        mems = [
            Memory(id=1158, type="fact", scope="global",
                   content="【文献中译署名规则】①《Puzzles in the Chinese Stock "
                           "Market（中译）.docx》落款「清和整理」——署名正确"),
        ]
        mgr = MemoryManager(memories_repo=self._Repo(mems), recall_per_turn_limit=3)
        picked = _run(mgr.recall_for_turn(
            "我今天开始阅读PUZZLES IN THE CHINESE STOCK MARKET，为论文开题做准备"))
        assert len(picked) == 1
        assert picked[0].id == 1158

    def test_chinese_domain_recall_with_multi_bigram(self):
        """纯中文但多词共现(今晚/电话/材料)必须召回 —— 单看覆盖率会误伤。"""
        mems = [
            Memory(id=1100, type="decision", scope="global",
                   content="今晚电话联系宗老师，需要一份文字材料"),
        ]
        mgr = MemoryManager(memories_repo=self._Repo(mems), recall_per_turn_limit=3)
        picked = _run(mgr.recall_for_turn("今晚电话联系，给我一份文字材料即可"))
        assert len(picked) == 1

    def test_token_quota_splits_en_and_zh(self):
        """长 query 里英文不得挤掉中文(实测初版 12 token 中中文仅剩一半)。"""
        q = ("我今天开始阅读PUZZLES IN THE CHINESE STOCK MARKET，"
             "为论文开题做准备了，就是读起来有很多专业名词")
        toks = extract_query_tokens(q, max_tokens=24)
        assert len(toks) <= 24
        assert any(t == "论文" for t in toks), "中文 token 必须保留配额"
        assert "puzzles" in toks, "英文专名必须保留"


# ── A-1 每轮召回 ──────────────────────────────────────────────────────────

class _FakeRepo:
    """recall_for_turn 的最小 fake: 只提供用到的两个方法。"""

    def __init__(self, memories: list[Memory]) -> None:
        self._mems = memories
        self.access_updates: list[list[int]] = []

    async def get_top_by_scopes(self, user_id=1, scopes=None, limit=300):
        allowed = set(scopes or ["global"])
        return [m for m in self._mems if m.scope in allowed]

    async def batch_update_access(self, memories):
        self.access_updates.append([m.id for m in memories])


class TestPerTurnRecall:
    def _mgr(self, mems, cap=2, limit=3):
        repo = _FakeRepo(mems)
        return MemoryManager(
            memories_repo=repo,
            inject_diversity_cap=cap,
            inject_diversity_threshold=0.40,
            recall_per_turn_limit=limit,
        ), repo

    def test_relevant_memory_found(self):
        m = Memory(id=1, type="fact", content="用户确定首选导师为曾松林",
                   importance=0.9, scope="global")
        mgr, _ = self._mgr([m])
        picked = _run(mgr.recall_for_turn("我之前说的导师是哪位"))
        assert len(picked) == 1
        assert picked[0].id == 1

    def test_unrelated_message_returns_empty(self):
        m = Memory(id=1, type="fact", content="用户确定首选导师为曾松林",
                   importance=0.9, scope="global")
        mgr, _ = self._mgr([m])
        picked = _run(mgr.recall_for_turn("帮我算一下复利终值"))
        assert picked == []

    def test_scope_filter_applied(self):
        """场景会话只查 global + 本场景, 不泄漏其他场景记忆。"""
        m_office = Memory(id=1, type="decision", content="导师是曾松林",
                          importance=0.9, scope="office")
        m_data = Memory(id=2, type="decision", content="导师是曾松林",
                        importance=0.9, scope="data_analysis")
        mgr, _ = self._mgr([m_office, m_data])
        picked = _run(mgr.recall_for_turn("导师是曾松林", scope="office"))
        assert [m.id for m in picked] == [1]

    def test_limit_respected(self):
        mems = [
            Memory(id=i, type="fact", content=f"曾松林导师信息条目{i}",
                   importance=0.9, scope="global")
            for i in range(1, 9)
        ]
        mgr, _ = self._mgr(mems, limit=3)
        picked = _run(mgr.recall_for_turn("曾松林导师"))
        assert len(picked) <= 3

    def test_disabled_returns_empty(self):
        """limit=0 时不召回(回滚开关)。"""
        m = Memory(id=1, type="fact", content="曾松林", importance=0.9)
        repo = _FakeRepo([m])
        mgr = MemoryManager(memories_repo=repo, recall_per_turn_limit=0)
        assert _run(mgr.recall_for_turn("曾松林")) == []

    def test_repo_failure_never_raises(self):
        """召回是增强能力, DB 挂了也绝不能中断对话。"""
        class _BoomRepo:
            async def get_top_by_scopes(self, **kw):
                raise RuntimeError("db down")
        mgr = MemoryManager(memories_repo=_BoomRepo(), recall_per_turn_limit=3)
        assert _run(mgr.recall_for_turn("曾松林")) == []

    def test_recall_applies_diversity(self):
        """每轮召回同样受多样性约束, 否则一次召回仍是同一决策的变体。"""
        mems = [
            Memory(id=i, type="decision",
                   content=f"用户确定首选导师为曾松林{'老师' * (i % 3)}",
                   importance=0.9, scope="global")
            for i in range(1, 6)
        ]
        mgr, _ = self._mgr(mems, cap=2, limit=5)
        picked = _run(mgr.recall_for_turn("曾松林导师"))
        assert len(picked) <= 2


# ── B-1 写入期去重与合并 ──────────────────────────────────────────────────

class _MergeRepo:
    def __init__(self, existing: list[Memory] | None = None) -> None:
        self.existing = existing or []
        self.exact_calls = 0
        self.archives: list[list[Memory]] = []
        self.promotions: list[tuple[int, str]] = []
        self.repeats: list[int] = []
        self.inserts: list[str] = []
        self._next_id = 900

    async def find_by_exact_content(self, content, scope=None):
        self.exact_calls += 1
        norm = " ".join(content.lower().split())
        return [
            m for m in self.existing
            if " ".join((m.content or "").lower().split()) == norm
        ]

    async def find_merge_candidates(self, content, scope=None, limit=200):
        return list(self.existing)

    async def archive_memories(self, memories, summaries=None):
        self.archives.append(list(memories))
        return len(memories)

    async def promote_content(self, mid, new_content, new_importance=None):
        self.promotions.append((mid, new_content))

    async def mark_repeat_access(self, mid):
        self.repeats.append(mid)

    async def insert(self, memory):
        self.inserts.append(memory.content)
        self._next_id += 1
        return self._next_id

    async def deactivate_todo_expired(self, user_id=1, ttl_days=0):
        return []

    async def deactivate_superseded(self, memories, summaries=None):
        return len(memories)


class TestWriteGovernance:
    def test_exact_duplicate_never_inserted(self):
        """生产库现存 8 组 20 行完全重复 —— 写入路径此前零去重。"""
        dup = Memory(id=1, type="decision", content="用户确定首选导师为曾松林",
                     importance=0.9, scope="global")
        repo = _MergeRepo([dup])
        mgr = MemoryManager(memories_repo=repo,
                            merge_similarity_threshold=0.70)
        out = _run(mgr.insert_with_merge(
            Memory(type="decision", content="用户确定首选导师为曾松林",
                   importance=0.9, scope="global")))
        assert out["action"] == "skipped_exact"
        assert repo.inserts == [], "完全相同不得重复入库"
        assert repo.repeats == [1], "应改为累加访问计数"

    def test_exact_dedup_active_even_when_merge_disabled(self):
        """精确去重零风险, 与语义合并开关无关。"""
        dup = Memory(id=1, type="decision", content="完全一样的内容",
                     importance=0.9, scope="global")
        repo = _MergeRepo([dup])
        mgr = MemoryManager(memories_repo=repo, merge_similarity_threshold=0.0)
        out = _run(mgr.insert_with_merge(
            Memory(type="decision", content="完全一样的内容", importance=0.9)))
        assert out["action"] == "skipped_exact"
        assert repo.inserts == []

    def test_merge_promotes_when_new_longer(self):
        """新表述更长 → 归档旧快照后替换, 信息量不降。

        样本为生产校准中唯一满足"sim>=0.70 且长度确实增长"的真实对
        (实测 sim=0.8000, len 9->11)。刻意避开"短句 + 大段补充"型 ——
        Jaccard 对长度差异敏感(实测扩展到 35 字后相似度仅 0.2353),
        那是算法固有特性而非缺陷, 见 test_length_dilution_*。
        """
        old = Memory(id=1, type="decision", content="用户确认覆盖全口径",
                     importance=0.9, scope="global")
        repo = _MergeRepo([old])
        mgr = MemoryManager(memories_repo=repo, merge_similarity_threshold=0.70)
        out = _run(mgr.insert_with_merge(
            Memory(type="decision", content="用户确认覆盖全口径统计",
                   importance=0.9)))
        assert out["action"] == "merged_promote"
        assert repo.promotions == [(1, "用户确认覆盖全口径统计")]
        assert repo.archives, "替换前必须归档快照(可追溯)"

    def test_merge_keeps_original_when_new_shorter(self):
        """新表述更短 → 不换 content, 只强化活跃度。**信息不降**。

        与 test_merge_promotes_when_new_longer 构成对称: 同一对文本
        (sim=0.8000), 反向写入(长 → 短)必须**不**替换 content。
        这是"合并=信息单调不降"最关键的一条断言 —— 若实现反向,
        会把更完整的表述替换成更简略的表述, 属信息丢失。
        """
        old = Memory(id=1, type="decision", content="用户确认覆盖全口径统计",
                     importance=0.9, scope="global")
        repo = _MergeRepo([old])
        mgr = MemoryManager(memories_repo=repo, merge_similarity_threshold=0.70)
        out = _run(mgr.insert_with_merge(
            Memory(type="decision", content="用户确认覆盖全口径", importance=0.9)))
        assert out["action"] == "merged_repeat"
        assert repo.promotions == [], "更短表述不得替换更完整表述"
        assert repo.repeats == [1], "应改为累加访问计数"
        assert repo.inserts == [], "不应新增第三条"

    def test_length_dilution_is_known_limitation(self):
        """锁定 Jaccard 的长度敏感性(算法固有特性, 非缺陷)。

        短句与其长扩展版的相似度只有 0.2353 —— 低于合并阈值 0.70, 因此
        **不会**被合并。这是刻意的保守取向: 宁可漏合并, 不可误合并。
        校准数据见设计文档 §二。
        """
        short = "用户选择执行B方案"
        long = "用户选择执行B方案，将两份材料合并成正式Word《技术尽调初步意见书》"
        assert jaccard(bigrams(short), bigrams(long)) < 0.70

    def test_merge_disabled_inserts_normally(self):
        """merge_similarity_threshold=0 时退化为直接插入(零回归)。"""
        old = Memory(id=1, type="decision", content="用户确定首选导师为曾松林",
                     importance=0.9, scope="global")
        repo = _MergeRepo([old])
        mgr = MemoryManager(memories_repo=repo, merge_similarity_threshold=0.0)
        out = _run(mgr.insert_with_merge(
            Memory(type="decision",
                   content="用户确定了首选导师为曾松林老师(已确认)", importance=0.9)))
        assert out["action"] == "inserted"
        assert len(repo.inserts) == 1

    def test_empty_content_rejected(self):
        mgr = MemoryManager(memories_repo=_MergeRepo([]))
        out = _run(mgr.insert_with_merge(Memory(type="fact", content="   ")))
        assert out["action"] == "skipped_exact"
        assert out["memory_id"] is None

    def test_different_content_not_merged(self):
        old = Memory(id=1, type="decision",
                     content="用户决定彻底清理 toolsAssembly 相关死代码",
                     importance=0.9, scope="global")
        repo = _MergeRepo([old])
        mgr = MemoryManager(memories_repo=repo, merge_similarity_threshold=0.70)
        out = _run(mgr.insert_with_merge(
            Memory(type="decision", content="用户确认覆盖全口径统计",
                   importance=0.9)))
        assert out["action"] == "inserted"

    def test_supersede_disabled_by_default(self):
        """B-3 默认关闭: 即使含替代标记也不降级旧条。"""
        old = Memory(id=1, type="decision",
                     content="用户暂定论文方向为机器学习×量化交易",
                     importance=0.9, scope="global")
        repo = _MergeRepo([old])
        mgr = MemoryManager(memories_repo=repo, merge_similarity_threshold=0.70)
        out = _run(mgr.insert_with_merge(
            Memory(type="decision",
                   content="用户暂定论文方向改为机器学习×量化交易(改为)",
                   importance=0.9)))
        assert out["superseded_ids"] == [], "默认不得降级"


# ── 工具 ──────────────────────────────────────────────────────────────────

def _run(coro):
    """同步跑协程(本文件全部被测方法都是纯逻辑/内存 fake, 无需真 DB)。"""
    import asyncio
    return asyncio.run(coro)
