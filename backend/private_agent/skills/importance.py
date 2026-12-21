"""importance 派生公式（spec §3）。

模型不再自评 importance；它是由字段**可复算**的派生值：

    importance = 0.30 * type_weight
               + 0.30 * usage_score
               + 0.20 * corroboration
               + 0.20 * recency

    type_weight    = correction 1.0 | failure 0.8 | success 0.4
    usage_score    = min(1.0, log1p(use_count) / log1p(10))
    corroboration  = min(1.0, (sample_count - 1) / 4)
    recency        = 1 / (1 + ln(1 + days_since_last_used))

`use_count` / `last_used_at` 首次写入置 `0` / `NULL`（此时 `recency` 取 `1.0`）。
"怎样算被用上"属 P2，本模块只定义公式与重算入口。

意义：`success` 权重天然 0.4，不需要人工干预压制；被反复印证（`sample_count` 增长）
的经验会自动浮上来。`correction`（用户纠错）天然最高。
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

__all__ = [
    "TYPE_WEIGHTS",
    "type_weight",
    "usage_score",
    "corroboration",
    "recency",
    "compute_importance",
]

# type_weight = correction 1.0 | failure 0.8 | success 0.4（未知类型按 success）
TYPE_WEIGHTS: dict[str, float] = {
    "correction": 1.0,
    "failure": 0.8,
    "success": 0.4,
}


def type_weight(lesson_type: str) -> float:
    """类型权重；未知类型回退 success 档（0.4）。"""
    return TYPE_WEIGHTS.get(str(lesson_type or "").strip(), TYPE_WEIGHTS["success"])


def usage_score(use_count: int) -> float:
    """`min(1.0, log1p(use_count) / log1p(10))` —— 10 次用满。"""
    n = max(0, int(use_count or 0))
    return min(1.0, math.log1p(n) / math.log1p(10))


def corroboration(sample_count: int) -> float:
    """`min(1.0, (sample_count - 1) / 4)` —— 首次写入 1 条 → 0；第 5 次合并满。"""
    s = max(1, int(sample_count or 1))
    return min(1.0, (s - 1) / 4.0)


def recency(
    last_used_at: datetime | None,
    now: datetime | None = None,
) -> float:
    """`1 / (1 + ln(1 + days_since_last_used))`；`last_used_at is None` → 1.0。"""
    if last_used_at is None:
        return 1.0
    lua = last_used_at
    n = now or datetime.now(timezone.utc)
    # naive/aware 混用会 TypeError（asyncpg 返回 aware；测试可能传 naive）
    if lua.tzinfo is None and n.tzinfo is not None:
        lua = lua.replace(tzinfo=timezone.utc)
    elif lua.tzinfo is not None and n.tzinfo is None:
        n = n.replace(tzinfo=timezone.utc)
    days = max(0.0, (n - lua).total_seconds() / 86400.0)
    return 1.0 / (1.0 + math.log1p(days))


def compute_importance(
    *,
    lesson_type: str = "success",
    use_count: int = 0,
    sample_count: int = 1,
    last_used_at: datetime | None = None,
    now: datetime | None = None,
) -> float:
    """按 spec §3 公式派生意愿分（0–1，4 位小数）。

    Args:
        lesson_type: `success` / `failure` / `correction`。
        use_count: 被用次数（P2 前恒 0）。
        sample_count: 被反复印证次数（首次 1）。
        last_used_at: 最近被用时间（None → recency=1.0）。
        now: 计算基准时间（测试用）。
    """
    val = (
        0.30 * type_weight(lesson_type)
        + 0.30 * usage_score(use_count)
        + 0.20 * corroboration(sample_count)
        + 0.20 * recency(last_used_at, now)
    )
    return round(max(0.0, min(1.0, val)), 4)
