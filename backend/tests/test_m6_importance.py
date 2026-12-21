"""M6 importance 派生公式单元测试（2026-12-15，spec §3）。

覆盖四项分量的边界、组合、排序断言（correction > failure > success）、
apply_merge 重算 importance。
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone

from private_agent.skills.gates import apply_merge
from private_agent.skills.importance import (
    TYPE_WEIGHTS,
    compute_importance,
    corroboration,
    recency,
    type_weight,
    usage_score,
)

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)


# ── 分量 ────────────────────────────────────────────────────────────────
def test_type_weights():
    assert type_weight("correction") == 1.0
    assert type_weight("failure") == 0.8
    assert type_weight("success") == 0.4
    assert type_weight("unknown") == 0.4
    assert type_weight(None) == 0.4
    assert TYPE_WEIGHTS == {"correction": 1.0, "failure": 0.8, "success": 0.4}


def test_usage_score_bounds():
    assert usage_score(0) == 0.0
    assert usage_score(10) == 1.0
    assert usage_score(100) == 1.0
    assert usage_score(-5) == 0.0
    mid = usage_score(5)
    assert 0.7 < mid < 0.8  # log1p(5)/log1p(10) ≈ 0.747


def test_corroboration_bounds():
    assert corroboration(1) == 0.0
    assert corroboration(5) == 1.0
    assert corroboration(2) == 0.25
    assert corroboration(99) == 1.0
    assert corroboration(0) == 0.0


def test_recency():
    assert recency(None) == 1.0
    assert recency(NOW, NOW) == 1.0
    one_day = recency(NOW - timedelta(days=1), NOW)
    assert abs(one_day - 1 / (1 + math.log(2))) < 1e-9      # ≈ .5906
    week = recency(NOW - timedelta(days=7), NOW)
    assert abs(week - 1 / (1 + math.log(8))) < 1e-9          # ≈ .3249
    assert recency(NOW - timedelta(days=3650), NOW) < 0.15
    # 未来时间不产生负 days
    assert recency(NOW + timedelta(days=10), NOW) == 1.0


def test_recency_naive_aware_mix_ok():
    naive = datetime(2026, 12, 14, 12, 0, 0)
    v = recency(naive, NOW)
    assert abs(v - 1 / (1 + math.log(2))) < 1e-9


# ── 组合与排序（验收断言）──────────────────────────────────────────────────
def test_new_success_failure_correction_values():
    kw = dict(use_count=0, sample_count=1, last_used_at=None)
    assert compute_importance(lesson_type="success", **kw) == 0.32      # .12+.2
    assert compute_importance(lesson_type="failure", **kw) == 0.44      # .24+.2
    assert compute_importance(lesson_type="correction", **kw) == 0.50   # .30+.2


def test_ordering_correction_gt_failure_gt_success():
    kw = dict(use_count=0, sample_count=1, last_used_at=None)
    vals = [compute_importance(lesson_type=t, **kw)
            for t in ("success", "failure", "correction")]
    assert vals[0] < vals[1] < vals[2]
    assert sorted(vals) == vals


def test_corroboration_raises_importance():
    assert compute_importance(lesson_type="success", sample_count=2) == 0.37
    assert compute_importance(lesson_type="success", sample_count=5) == 0.52


def test_usage_raises_importance_to_cap():
    v10 = compute_importance(lesson_type="success", use_count=10)
    assert v10 == 0.62   # 0.12 + 0.30 + 0 + 0.20
    assert compute_importance(lesson_type="success", use_count=1000) == 0.62


def test_recent_decay_lowers_importance():
    fresh = compute_importance(lesson_type="success", last_used_at=NOW, now=NOW)
    old = compute_importance(lesson_type="success",
                             last_used_at=NOW - timedelta(days=30), now=NOW)
    assert fresh == 0.32
    assert old < fresh
    assert old >= 0.12  # 下限：0.30*0.4


def test_value_range():
    for t in ("success", "failure", "correction", "weird"):
        for uc in (0, 1, 10, 99):
            for sc in (1, 2, 5, 50):
                v = compute_importance(lesson_type=t, use_count=uc,
                                       sample_count=sc, now=NOW)
                assert 0.0 <= v <= 1.0


# ── apply_merge 重算 ─────────────────────────────────────────────────────
class FakeConn:
    def __init__(self, row):
        self.row = row
        self.sqls = []

    async def fetchrow(self, sql, *args):
        self.sqls.append(sql)
        return self.row

    async def execute(self, sql, *args):
        self.sqls.append(sql)
        return "UPDATE 1"


def test_apply_merge_recomputes_importance():
    conn = FakeConn({"procedure": "[]", "sample_count": 1,
                     "lesson_type": "success", "use_count": 0,
                     "last_used_at": None})
    proc = [{"order": 1, "action": "一个足够长的具体动作步骤", "tool": "tool:builtin:file_read"}]
    res = asyncio.run(apply_merge(conn, target_id=5, new_procedure=proc))
    assert res["sample_count"] == 2
    assert res["procedure_updated"] is True
    assert res["importance"] == 0.37   # 0.12 + 0.05 + 0.2
    assert any("importance = $4" in s for s in conn.sqls)
    # SQL 参数里带新 importance
    assert any("importance" in s for s in conn.sqls)


def test_apply_merge_missing_columns_defaults():
    """旧/简化行缺 lesson_type 等列 → 用默认值也算得出（不崩）。"""
    conn = FakeConn({"procedure": "[]", "sample_count": 1})
    res = asyncio.run(apply_merge(conn, target_id=5, new_procedure=[]))
    assert res["importance"] == 0.37      # success 默认
