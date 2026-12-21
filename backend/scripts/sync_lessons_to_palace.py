"""skill_lessons → 记忆宫殿镜像同步（2026-12-13）。

架构定位（重要）：
    **PG 是唯一权威源，Palace 是单向只读镜像。**
    理由：合并要原子 UPDATE、判重要唯一索引、偏差要外键 JOIN —— ChromaDB 都不具备。
    禁止反向写（Palace → PG），否则 WorkBuddy 与 PA 会产生两份不同的经验。

结构：
    wing = capability_skills
    room = family（11 族）
    drawer content = 结构化文本（任务 + procedure + 反事实 + PG 回指）
    source_file   = "pg:skill_lessons:<id>"（幂等键 + 追溯）

用法：
    python scripts/sync_lessons_to_palace.py --dry-run        # 只打印统计与前 2 条样例
    python scripts/sync_lessons_to_palace.py --limit 3        # 先试同步 3 条
    python scripts/sync_lessons_to_palace.py                  # 全量（跳过已存在）
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import asyncpg
import httpx

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
sys.path.insert(0, str(BACKEND))

PALACE_URL = "http://127.0.0.1:8137/mcp"
WING = "capability_skills"
ADDED_BY = "sync:2026-12-13"


def db_pwd() -> str:
    for line in (BACKEND / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("PA_DB_PASSWORD="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _short_tool(ref: str) -> str:
    if ref.startswith("tool:builtin:"):
        return ref.split("tool:builtin:", 1)[1]
    if ref.startswith("tool:mcp:"):
        return ref.split("tool:mcp:", 1)[1]
    return ref or "-"


def build_content(row: dict) -> str:
    """构造 drawer 正文 —— **摘要卡模式**（2026-12-13 改）。

    为什么不存完整 procedure：mempalace 的检索单位是 chunk（约 500 字符一处），
    完整 procedure（5-6 步、800~1200 字符）必然被切成多块，检索返回的是半句话
    碎片（实测返回 "ulator 输出档位/价格区间…" 这种残句），既不可读也无法使用。

    因此 Palace 只承担**语义索引 + 定位**：存一张自包含的摘要卡，
    完整 procedure 留在 PG（权威源），卡里带 pg_id 回指。
    使用流程：Palace 语义搜到卡 → 按 pg_id 回 PG 取完整步骤。
    """
    proc = row.get("procedure") or []
    if isinstance(proc, str):
        try:
            proc = json.loads(proc)
        except Exception:  # noqa: BLE001
            proc = []

    head = f"[capability] pg_id={row['id']} | {row.get('family')} | {row.get('lesson_type')}"
    if row.get("tool_fingerprint"):
        head += f" | fp={row['tool_fingerprint']}"
    if row.get("legacy"):
        head += " | legacy"

    # 要点：每步保留 action 前 14 字 + args_hint 前 18 字
    # （args_hint 里的 HTTP_PROXY / NO_PROXY / 429 / 分位 这类词是召回主锚点，
    #  早期版本把它们全丢了，query 与卡片相似度一度掉到 0.37）
    outline_lines: list[str] = []
    for s in proc[:4]:
        if not isinstance(s, dict):
            continue
        act = (s.get("action") or "")[:14].strip()
        hint = (s.get("args_hint") or "")[:18].strip()
        piece = f"{s.get('order', '?')}.{act}"
        if hint:
            piece += f"｜{hint}"
        outline_lines.append(piece)
    outline = "\n".join(outline_lines)

    # 工具列表：优先取自 procedure；legacy 无 procedure 时回退到 tool_chain
    # （2026-12-13 修：原只读 procedure，导致 119 条 legacy 卡片完全没有工具信息，
    #  而它们的 tool_chain 里其实有数据，白丢可检索的关键词）
    tools: list[str] = []
    for s in proc:
        if not isinstance(s, dict):
            continue
        t = _short_tool(s.get("tool") or "")
        if t and t != "-" and t not in tools:
            tools.append(t)
    if not tools:
        # asyncpg 把 JSONB 返回为 str（项目已知坑），必须先解析，
        # 否则遍历字符串会得到单个字符（实测输出 "[, \", m, e, o"）
        chain = row.get("tool_chain") or []
        if isinstance(chain, str):
            try:
                chain = json.loads(chain)
            except Exception:  # noqa: BLE001
                chain = []
        if not isinstance(chain, list):
            chain = []
        for item in chain:
            name = item.get("name") if isinstance(item, dict) else str(item)
            name = (name or "").strip()
            if not name:
                continue
            if name.startswith("mcp__"):
                parts = name.split("__")
                short = f"{parts[1]}/{parts[2]}" if len(parts) >= 3 else name
            else:
                short = name
            if short not in tools:
                tools.append(short)

    cf = row.get("counterfactual") or {}
    if isinstance(cf, str):
        try:
            cf = json.loads(cf)
        except Exception:  # noqa: BLE001
            cf = {}
    avoid = str(cf.get("without") or "")[:40] if isinstance(cf, dict) else ""

    lines = [
        head,
        f"任务: {(row.get('task_summary') or '')[:85]}",
    ]
    if outline:
        lines.append("步骤:")
        lines.append(outline)
    if tools:
        lines.append(f"工具: {', '.join(tools[:5])}")
    if avoid:
        lines.append(f"不采纳会: {avoid}")
    lines.append(f"完整 procedure: PG skill_lessons#{row['id']}")
    return "\n".join(lines)


class Palace:
    """最小 MCP over HTTP 客户端（仅 initialize / tools/call）。"""

    def __init__(self, url: str) -> None:
        self._url = url
        self._cli = httpx.Client(
            timeout=30.0,
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )
        self._id = 0

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        r = self._cli.post(
            self._url,
            json={"jsonrpc": "2.0", "id": self._id, "method": method,
                  "params": params or {}},
        )
        r.raise_for_status()
        data = r.json()
        if "error" in data:
            raise RuntimeError(f"palace error: {data['error']}")
        return data.get("result") or {}

    def init(self) -> dict:
        return self._rpc("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "pa-sync", "version": "1"},
        })

    def call(self, tool: str, args: dict) -> dict:
        res = self._rpc("tools/call", {"name": tool, "arguments": args})
        # MCP 返回 {"content": [{"type": "text", "text": "..."}]}
        texts = [c.get("text", "") for c in (res.get("content") or [])
                 if isinstance(c, dict)]
        joined = "\n".join(texts)
        try:
            return json.loads(joined) if joined.strip().startswith(("{", "[")) else {"raw": joined}
        except Exception:  # noqa: BLE001
            return {"raw": joined}

    def close(self) -> None:
        self._cli.close()


def existing_sources(p: Palace) -> set[str]:
    """列出 wing 下已同步的 source（分页）。"""
    found: set[str] = set()
    offset = 0
    while True:
        res = p.call("mempalace_list_drawers",
                     {"wing": WING, "limit": 100, "offset": offset})
        drawers = res.get("drawers") or []
        if not drawers:
            break
        for d in drawers:
            # 2026-12-13 修复: source_file 在 metadata 里，不在顶层。
            # 原实现 d.get("source_file") 恒为空 → existing_sources 永远返回空集，
            # 每次同步都全量重发，靠 add_drawer 内部去重兜住（不可依赖：内容微调就会重复建）。
            meta = d.get("metadata") or {}
            src = meta.get("source_file") or d.get("source_file") or ""
            if src:
                found.add(src)
        total = res.get("total") or 0
        offset += len(drawers)
        if offset >= total:
            break
    return found


async def load_rows(limit: int = 0) -> list[dict]:
    conn = await asyncpg.connect(
        host="127.0.0.1", port=5432, user="postgres",
        password=db_pwd(), database="private_agent",
    )
    try:
        sql = """
            SELECT id, scope, family, lesson_type, task_summary, lesson_content,
                   procedure, counterfactual, tool_fingerprint, legacy
            FROM skill_lessons
            WHERE is_active AND family IS NOT NULL
            ORDER BY family, id
        """
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [dict(r) for r in await conn.fetch(sql)]
    finally:
        await conn.close()


def all_drawer_ids(p: Palace) -> list[str]:
    """列出 wing 下全部 drawer_id（drawer 级，非 chunk）。"""
    ids: list[str] = []
    offset = 0
    while True:
        res = p.call("mempalace_list_drawers",
                     {"wing": WING, "limit": 100, "offset": offset})
        drawers = res.get("drawers") or []
        if not drawers:
            break
        for d in drawers:
            did = d.get("drawer_id")
            if did:
                ids.append(did)
        offset += len(drawers)
        if offset >= (res.get("total") or 0):
            break
    return ids


def reset_wing(p: Palace, dry: bool) -> None:
    """清空本 wing 的镜像（仅 capability_skills，不动其他 wing）。"""
    ids = all_drawer_ids(p)
    print(f"wing={WING} 现有 {len(ids)} 个 drawer")
    if dry:
        print("（dry-run，未删除）")
        return
    ok = fail = 0
    for i, did in enumerate(ids, 1):
        try:
            p.call("mempalace_delete_drawer", {"drawer_id": did})
            ok += 1
        except Exception as e:  # noqa: BLE001
            fail += 1
            if fail <= 3:
                print(f"  删除失败 {did}: {type(e).__name__}: {e}")
        if i % 25 == 0:
            print(f"  已删 {i}/{len(ids)}")
    print(f"清理完成: 删除 {ok} / 失败 {fail}")


def main(dry: bool, limit: int, reset: bool) -> None:
    if reset:
        p0 = Palace(PALACE_URL)
        try:
            p0.init()
            reset_wing(p0, dry)
        finally:
            p0.close()
        # --reset 只做清理即退出（不依赖 PG）；重建由单独一次运行触发
        return

    rows = asyncio.run(load_rows(limit))
    print(f"待同步 {len(rows)} 条（family 非空的活跃经验）")
    if dry:
        from collections import Counter
        for fam, n in Counter(r["family"] for r in rows).most_common():
            print(f"  room={fam:16s} {n:3d}")
        print("\n--- 样例 ---")
        for r in rows[:2]:
            print(f"\n[room={r['family']}] {build_content(r)[:400]}")
        print("\n加 --limit N 或直接运行才写入。")
        return

    p = Palace(PALACE_URL)
    try:
        info = p.init()
        print(f"palace: {info.get('serverInfo')}")
        done = existing_sources(p)
        print(f"已存在 {len(done)} 条镜像，开始增量同步…")

        ok = skip = fail = 0
        for i, r in enumerate(rows, 1):
            src = f"pg:skill_lessons:{r['id']}"
            if src in done:
                skip += 1
                continue
            try:
                p.call("mempalace_add_drawer", {
                    "wing": WING,
                    "room": r["family"],
                    "content": build_content(r),
                    "source_file": src,
                    "added_by": ADDED_BY,
                })
                ok += 1
            except Exception as e:  # noqa: BLE001
                fail += 1
                if fail <= 3:
                    print(f"  [{r['id']}] 失败: {type(e).__name__}: {e}")
            if i % 25 == 0:
                print(f"  进度 {i}/{len(rows)} (新增 {ok} / 跳过 {skip} / 失败 {fail})")
        print(f"完成: 新增 {ok} / 跳过 {skip} / 失败 {fail}")
    finally:
        p.close()


if __name__ == "__main__":
    # 只有显式 --dry-run 才只打印；带 --limit N / --reset 或无参数均为执行
    dry = "--dry-run" in sys.argv
    reset = "--reset" in sys.argv
    lim = 0
    if "--limit" in sys.argv:
        try:
            lim = int(sys.argv[sys.argv.index("--limit") + 1])
        except (IndexError, ValueError):
            lim = 0
    main(dry, lim, reset)
