"""M0 存量处置执行（2026-12-13）。

依据 docs/spec-2026-12-13-task-signature-and-gates.md §4.3 / §4.4（含 §4.4.3 八条改判）。

处置分布（151+119+4+18+3 = 295）：
  保留-升级 151  → 已由 _backfill_apply.py 写入 procedure/vec，本脚本不动
  保留-legacy 119 → 补 family + tool_fingerprint；procedure='[]'；legacy=true
  归档-咨询类   4 → is_active=false, archived_reason='boundary_consult'
  归档-转常驻  18 → is_active=false, archived_reason='to_system_prompt'
  合并吸收      3 → is_active=false, archived_reason='absorbed'；101 sample_count=4

用法：
    python scripts/m0_apply.py --dry-run     # 只打印影响面与守恒校验
    python scripts/m0_apply.py --apply       # 事务执行
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path

import asyncpg

BACKEND = Path(__file__).resolve().parents[1]
LOGS = BACKEND / "logs"
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(LOGS))

from _lessons_triage_v5 import dispose  # noqa: E402

# ── 人工判定（spec §4.4 + §4.4.3）────────────────────────────────────────
MANUAL_UPGRADE = {
    13, 26, 34, 35, 49, 69, 101, 109, 123, 144, 157, 169, 174, 175, 208,
    214, 217, 226, 227, 234, 235, 236, 241, 244, 293,
}
MANUAL_LEGACY = {115, 138}
TO_PROMPT_PROCESS = {2, 41, 164, 166, 173, 184, 189, 198, 209, 232, 237, 246}
TO_PROMPT_SAFETY = {65, 67, 92, 103, 104, 105}
MANUAL_MERGE = {99, 100, 117}
MERGE_CANONICAL = 101

# fingerprint 用的内置名单（与 spec §1.4 一致）
BUILTINS = {
    "calculator", "code_execution", "datetime", "file_read", "file_write",
    "http_request", "search_knowledge", "web_search", "read_artifact",
    "memory_search", "memory_save", "search_lessons", "system_capabilities",
    "render_preview", "delegate_subtask",
}
FP_EXCLUDE = {"web_search", "memory_search", "search_lessons", "system_capabilities"}


def fingerprint_of_chain(chain: list) -> str | None:
    """由 tool_chain 计算指纹（spec §1.4）：MCP 归一为 tool:mcp:*，排除只读侦查类。"""
    refs: set[str] = set()
    for item in chain or []:
        name = item.get("name") if isinstance(item, dict) else str(item)
        name = (name or "").strip()
        if not name:
            continue
        if name.startswith("mcp__"):
            refs.add("tool:mcp:*")
        elif name in BUILTINS:
            if name not in FP_EXCLUDE:
                refs.add(f"tool:builtin:{name}")
        else:
            refs.add("tool:mcp:*")  # 未知来源保守归 MCP
    if not refs:
        return None
    return hashlib.sha1("|".join(sorted(refs)).encode()).hexdigest()[:8]


def build_plan() -> dict[str, list[int]]:
    rows = [json.loads(l) for l in (LOGS / "_lessons_dump.jsonl")
            .read_text(encoding="utf-8").splitlines() if l.strip()]
    fam = {int(k): v for k, v in json.loads(
        (LOGS / "_family_llm.json").read_text(encoding="utf-8")).items()}

    plan: dict[str, list[int]] = {
        "upgrade": [], "legacy": [], "consult": [], "to_prompt": [], "merge": [],
    }
    chains: dict[int, list] = {}
    for r in rows:
        rid = r["id"]
        chains[rid] = r.get("chain") or []
        auto, _ = dispose(r)
        if rid in MANUAL_UPGRADE or auto == "保留-升级":
            plan["upgrade"].append(rid)
        elif rid in MANUAL_LEGACY or auto == "保留-标记legacy":
            plan["legacy"].append(rid)
        elif rid in TO_PROMPT_PROCESS or rid in TO_PROMPT_SAFETY:
            plan["to_prompt"].append(rid)
        elif rid in MANUAL_MERGE:
            plan["merge"].append(rid)
        elif auto == "归档-咨询类":
            plan["consult"].append(rid)
        else:
            plan["consult"].append(rid)
    plan["_chains"] = chains  # type: ignore[assignment]
    plan["_family"] = fam    # type: ignore[assignment]
    return plan


def db_pwd() -> str:
    for line in (BACKEND / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("PA_DB_PASSWORD="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


async def main(apply: bool) -> None:
    plan = build_plan()
    chains = plan.pop("_chains")
    fam = plan.pop("_family")

    n = {k: len(v) for k, v in plan.items()}
    expect = {"upgrade": 151, "legacy": 119, "consult": 4, "to_prompt": 18, "merge": 3}
    total = sum(n.values())
    print("=== 处置分布 ===")
    for k, label in (("upgrade", "保留-升级"), ("legacy", "保留-legacy"),
                     ("consult", "归档-咨询"), ("to_prompt", "归档-转常驻"),
                     ("merge", "合并吸收")):
        ok = "OK" if n[k] == expect[k] else f"期望{expect[k]}!"
        print(f"  {label:12s} {n[k]:4d}  {ok}")
    print(f"  {'合计':12s} {total:4d}  {'OK' if total == 295 else '不等于295!'}")

    if n["upgrade"] != expect["upgrade"] or total != 295:
        print("\n分布不符 spec，中止（请先核对判定表）")
        return

    # legacy 指纹客户端预算，避免 SQL 里算
    legacy_fp = {rid: fingerprint_of_chain(chains.get(rid)) for rid in plan["legacy"]}
    no_fp = [rid for rid, fp in legacy_fp.items() if not fp]

    if not apply:
        print(f"\n[legacy] 119 条将补 family；指纹算不出 {len(no_fp)} 条 {no_fp[:8]}")
        print(f"[consult] {plan['consult']}")
        print(f"[to_prompt] {plan['to_prompt']}")
        print(f"[merge] {plan['merge']} -> canonical {MERGE_CANONICAL}")
        print("\n加 --apply 才执行。")
        return

    conn = await asyncpg.connect(
        host="127.0.0.1", port=5432, user="postgres",
        password=db_pwd(), database="private_agent",
    )
    try:
        async with conn.transaction():
            # 1) legacy：补 family + fingerprint，清 procedure，标 legacy
            for rid in plan["legacy"]:
                await conn.execute(
                    "UPDATE skill_lessons SET family=$2, tool_fingerprint=$3, "
                    "procedure='[]'::jsonb, legacy=TRUE, updated_at=now() WHERE id=$1",
                    rid, fam.get(rid, "other"), legacy_fp[rid],
                )
            # 2) 咨询归档
            await conn.execute(
                "UPDATE skill_lessons SET is_active=FALSE, "
                "archived_reason='boundary_consult', updated_at=now() "
                "WHERE id = ANY($1::bigint[])", plan["consult"])
            # 3) 转常驻
            await conn.execute(
                "UPDATE skill_lessons SET is_active=FALSE, "
                "archived_reason='to_system_prompt', updated_at=now() "
                "WHERE id = ANY($1::bigint[])", plan["to_prompt"])
            # 4) 合并吸收 + canonical 计数
            await conn.execute(
                "UPDATE skill_lessons SET is_active=FALSE, "
                "archived_reason='absorbed', updated_at=now() "
                "WHERE id = ANY($1::bigint[])", plan["merge"])
            await conn.execute(
                "UPDATE skill_lessons SET sample_count=$2, updated_at=now() WHERE id=$1",
                MERGE_CANONICAL, 1 + len(plan["merge"]),
            )

        # 守恒校验
        act = await conn.fetchval(
            "SELECT count(*) FROM skill_lessons WHERE is_active")
        legacy = await conn.fetchval(
            "SELECT count(*) FROM skill_lessons WHERE legacy")
        fam_ok = await conn.fetchval(
            "SELECT count(*) FROM skill_lessons WHERE is_active AND family IS NOT NULL")
        reasons = await conn.fetch(
            "SELECT archived_reason, count(*) n FROM skill_lessons "
            "WHERE NOT is_active AND archived_reason IS NOT NULL "
            "GROUP BY 1 ORDER BY 1")
        print(f"\n执行完成: is_active={act} legacy={legacy} 活跃且有family={fam_ok}")
        for r in reasons:
            print(f"  archived_reason={r['archived_reason']}: {r['n']}")
        expect_act = 151 + 119
        print("守恒:", "OK" if act == expect_act else f"期望 {expect_act}")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main("--apply" in sys.argv))
