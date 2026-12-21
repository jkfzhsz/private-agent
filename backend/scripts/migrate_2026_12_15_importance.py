"""M6 存量迁移（2026-12-15）：importance 改为派生值。

对 `is_active AND procedure <> '[]'` 的经验按 spec §3 公式重算：
- type_weight ← lesson_type
- usage_score ← use_count（P2 前恒 0）
- corroboration ← sample_count
- recency ← last_used_at（NULL → 1.0）

用法：
    python scripts/migrate_2026_12_15_importance.py --dry-run
    python scripts/migrate_2026_12_15_importance.py --apply
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import asyncpg

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from private_agent.skills.importance import compute_importance  # noqa: E402


def pwd() -> str:
    for line in (BACKEND / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("PA_DB_PASSWORD="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


async def main(apply: bool) -> None:
    conn = await asyncpg.connect(
        host="127.0.0.1", port=5432, user="postgres",
        password=pwd(), database="private_agent",
    )
    try:
        rows = await conn.fetch(
            "SELECT id, lesson_type, importance, sample_count, use_count, last_used_at "
            "FROM skill_lessons WHERE is_active AND procedure <> '[]'::jsonb ORDER BY id")
        plan = []
        for r in rows:
            new_imp = compute_importance(
                lesson_type=r["lesson_type"],
                use_count=r["use_count"] or 0,
                sample_count=r["sample_count"] or 1,
                last_used_at=r["last_used_at"],
            )
            plan.append((r["id"], float(r["importance"]), new_imp,
                         r["lesson_type"], r["sample_count"], r["use_count"]))

        old = [p[1] for p in plan]
        new = [p[2] for p in plan]
        up = sum(1 for p in plan if p[2] > p[1] + 1e-9)
        down = sum(1 for p in plan if p[2] < p[1] - 1e-9)
        print(f"待迁移 {len(plan)} 条")
        print(f"旧 importance: min={min(old):.3f} max={max(old):.3f} mean={sum(old)/len(old):.3f}")
        print(f"新 importance: min={min(new):.3f} max={max(new):.3f} mean={sum(new)/len(new):.3f}")
        print(f"升 {up} / 降 {down} / 不变 {len(plan)-up-down}")
        from collections import Counter
        print("新值分布:", dict(Counter(round(x, 2) for x in new).most_common(8)))
        print("use_count 非零:", sum(1 for p in plan if p[5]), "| last_used_at 非空(近似):",
              sum(1 for r in rows if r["last_used_at"] is not None))

        if not apply:
            print("\n加 --apply 写库。")
            return
        async with conn.transaction():
            for pid, _o, n, *_ in plan:
                await conn.execute(
                    "UPDATE skill_lessons SET importance=$2, updated_at=now() WHERE id=$1",
                    pid, n)
        print(f"已写 {len(plan)} 条")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main("--apply" in sys.argv))
