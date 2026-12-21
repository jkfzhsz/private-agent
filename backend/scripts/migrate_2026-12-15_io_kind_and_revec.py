"""存量迁移（2026-12-15）：补 input_kind/output_kind + 按三段 canonical 重算 vec。

背景（M2 完成时发现的存量不一致）：
- spec §1.1 的 canonical_text 是 `family | output_kind | task_summary`（三段）
- 2026-12-13 回填时算的是 `family | summary`（两段），且 input_kind/output_kind 列全 NULL
- 新写入走三段、存量走两段 → 同一向量空间里混着两种口径，M3 门三的 cos 会把口径差算进相似度

本脚本：
1. 用 `infer_io_kind`（M2，纯代码）从 procedure 每步的 tool + args_hint + action 推 io_kind
   （存量没有原始 tool_calls，把 procedure 归一成同形输入）
2. 151 条活跃升级经验按三段 canonical 重算 `vec`（EmbeddingService）
3. 写回 input_kind / output_kind / vec / vec_model

用法：
    python scripts/migrate_2026-12-15_io_kind_and_revec.py --dry-run   # 只看推导分布
    python scripts/migrate_2026-12-15_io_kind_and_revec.py --apply     # 计算并写库
"""
from __future__ import annotations

import asyncio
import json
import sys
from collections import Counter
from pathlib import Path

import asyncpg

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from private_agent.skills.signature import (  # noqa: E402
    canonical_text,
    infer_io_kind,
)

DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"

# 正文关键词兜底（2026-12-15 实测：procedure 的 args_hint 常不含路径 → output=answer 81 条，
# 其中 doc_edit 17/25、doc_translate 4/5 明显应为 docx）。仅在 procedure 推导为 answer 时用。
_TEXT_KIND_PATTERNS = (
    ("docx", r"\\.docx|Word\\s*文档|word\\s*文档|docx"),
    ("pptx", r"\\.pptx|PPT|ppt"),
    ("xlsx", r"\\.xlsx|Excel|excel|表格文件"),
    ("code", r"\\.py\\b|\\.js\\b|脚本|代码文件"),
    ("report_text", r"\\.md\\b|\\.html|HTML|单页|网页|报告"),
)


def _guess_output_by_text(text: str) -> str | None:
    import re
    blob = text or ""
    for kind, pat in _TEXT_KIND_PATTERNS:
        if re.search(pat, blob):
            return kind
    return None


def db_pwd() -> str:
    for line in (BACKEND / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("PA_DB_PASSWORD="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _tool_short(ref: str) -> str:
    """capability-ref → 工具短名（infer_io_kind 只认短名）。"""
    s = (ref or "").strip()
    if s.startswith("tool:builtin:"):
        return s[len("tool:builtin:"):]
    if s.startswith("tool:mcp:"):
        return s.rsplit("/", 1)[-1]
    return s


def _io_of(procedure: list) -> tuple[str, str]:
    calls = []
    for s in procedure or []:
        if not isinstance(s, dict):
            continue
        calls.append({
            "name": _tool_short(s.get("tool") or ""),
            "args": f"{s.get('args_hint') or ''} {s.get('action') or ''}",
        })
    return infer_io_kind(calls)


async def main(apply: bool) -> None:
    conn = await asyncpg.connect(
        host="127.0.0.1", port=5432, user="postgres",
        password=db_pwd(), database="private_agent",
    )
    try:
        rows = await conn.fetch(
            """
            SELECT id, family, task_summary, procedure, is_active, lesson_content
            FROM skill_lessons
            WHERE is_active AND procedure <> '[]'::jsonb
            ORDER BY id
            """
        )
    finally:
        await conn.close()

    planned: list[tuple] = []
    out_dist: Counter = Counter()
    in_dist: Counter = Counter()
    for r in rows:
        proc = r["procedure"]
        if isinstance(proc, str):
            try:
                proc = json.loads(proc)
            except Exception:  # noqa: BLE001
                proc = []
        ik, ok = _io_of(proc or [])
        if ok == "answer":
            guess = _guess_output_by_text(
                f"{r['task_summary'] or ''} {r['lesson_content'] or ''}")
            if guess:
                ok = guess
        out_dist[ok] += 1
        in_dist[ik] += 1
        planned.append((r["id"], r["family"], ik, ok, r["task_summary"]))

    print(f"待迁移 {len(planned)} 条（active + procedure 非空）")
    print("output_kind 分布:", dict(out_dist.most_common()))
    print("input_kind  分布:", dict(in_dist.most_common()))
    unknown_out = out_dist.get("answer", 0) + out_dist.get("none", 0)
    print(f"（output 落到 answer/none 的 {unknown_out} 条 —— procedure 未暴露文件扩展名，属近似）")

    # family × output_kind 交叉表（判断推导是否合理）
    cross: dict[str, Counter] = {}
    for pid, fam, ik, ok, ts in planned:
        cross.setdefault(fam or "?", Counter())[ok] += 1
    print("\nfamily × output_kind:")
    for fam, cnt in sorted(cross.items(), key=lambda kv: -sum(kv[1].values())):
        print(f"  {fam:16s} {dict(cnt.most_common())}")

    if not apply:
        print("\n样例 5 条:")
        for pid, fam, ik, ok, ts in planned[:5]:
            print(f"  [{pid}] {fam:14s} in={ik:6s} out={ok:12s} | {(ts or '')[:36]}")
        print("\n加 --apply 才计算向量并写库。")
        return

    # 1) 写 io_kind（先落，不等 embed 完成）
    conn = await asyncpg.connect(
        host="127.0.0.1", port=5432, user="postgres",
        password=db_pwd(), database="private_agent",
    )
    try:
        async with conn.transaction():
            await conn.executemany(
                "UPDATE skill_lessons SET input_kind=$2, output_kind=$3, updated_at=now() "
                "WHERE id=$1",
                [(pid, ik, ok) for pid, _f, ik, ok, _ts in planned],
            )
        print(f"io_kind 已写入 {len(planned)} 条")

        # 计算向量
        from private_agent.knowledge.factory import build_embedding_service

        svc = build_embedding_service()
        print("embedding service 就绪，开始重算向量…")
        done = 0
        for pid, fam, ik, ok, ts in planned:
            text = canonical_text(fam or "other", ok, ts or "")
            vec = await svc.embed_single(text)
            # asyncpg 不能把 list 直接绑到 ::vector（expected str）——传字面量字符串
            vec_literal = "[" + ",".join(f"{x:.6f}" for x in vec) + "]"
            await conn.execute(
                "UPDATE skill_lessons SET vec=$2::text::vector, vec_model=$3, updated_at=now() "
                "WHERE id=$1",
                pid, vec_literal, DEFAULT_MODEL,
            )
            done += 1
            if done % 25 == 0:
                print(f"  已重算 {done}/{len(planned)}")

        n_ok = await conn.fetchval(
            "SELECT count(*) FROM skill_lessons WHERE is_active AND procedure<>'[]'::jsonb "
            "AND vec IS NOT NULL AND input_kind IS NOT NULL AND output_kind IS NOT NULL")
        dims = await conn.fetchval(
            "SELECT min(vector_dims(vec))||'-'||max(vector_dims(vec)) FROM skill_lessons WHERE is_active AND vec IS NOT NULL")
        print(f"完成: {done} 条重算；校验 vec+io_kind 非空={n_ok}/{len(planned)}；dims={dims}")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main("--apply" in sys.argv))
