"""skill_lessons 能力沉淀契约迁移 —— 独立执行入口（2026-12-13）。

实现已并入 `private_agent/storage/migrations.py::migrate_skill_lessons_capability`，
由 `run_all()` 在启动时自动执行。本脚本只是**手动入口**，不重复定义 SQL
（避免两份定义漂移）。

用法：
    python scripts/migrate_skill_lessons_capability.py            # dry-run，只打印
    python scripts/migrate_skill_lessons_capability.py --apply    # 连库执行并自检
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import asyncpg

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from private_agent.storage.migrations import (  # noqa: E402
    _SKILL_CAP_COLUMNS,
    _SKILL_CAP_CONSTRAINTS,
    _SKILL_CAP_INDEXES,
    migrate_skill_lessons_capability,
)


def db_pwd() -> str:
    for line in (BACKEND / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("PA_DB_PASSWORD="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _dry_run() -> None:
    print("迁移实现位于 private_agent/storage/migrations.py"
          "::migrate_skill_lessons_capability")
    print(f"将确保 {len(_SKILL_CAP_COLUMNS)} 列：{', '.join(_SKILL_CAP_COLUMNS)}")
    print(f"索引 {len(_SKILL_CAP_INDEXES)} 个：{', '.join(_SKILL_CAP_INDEXES)}")
    print(f"约束 {len(_SKILL_CAP_CONSTRAINTS)} 个：{', '.join(_SKILL_CAP_CONSTRAINTS)}")
    print("\n加 --apply 才连库执行（幂等，可重复运行）。")


async def _apply() -> None:
    pwd = db_pwd()
    if not pwd:
        print("未找到 PA_DB_PASSWORD，中止")
        return
    conn = await asyncpg.connect(
        host="127.0.0.1", port=5432, user="postgres",
        password=pwd, database="private_agent",
    )
    try:
        async with conn.transaction():
            res = await migrate_skill_lessons_capability(conn)
        print(f"[applied] {res}")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(_apply()) if "--apply" in sys.argv else _dry_run()
