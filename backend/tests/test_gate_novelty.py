"""门三（新颖性门 + 三分类）单元测试（M3-门三，2026-12-15）。

覆盖 spec §2.3–§2.4：双阈值（0.88 / 0.92 / 0.85）、具区分性、
A11 收紧档、A14 legacy 不作候选、降级纯指纹、merge 动作。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from private_agent.skills import gates
from private_agent.skills.gates import (
    DIVERGENCE_THRESHOLD,
    MERGE_THRESHOLD,
    MERGE_THRESHOLD_TIGHT,
    Candidate,
    NoveltyDecision,
    apply_merge,
    fingerprint_only_classify,
    gate_novelty,
    is_discriminating,
    three_way_classify,
)


def _proc(tools=("tool:builtin:code_execution",)):
    return [{"order": i + 1, "action": "做点事情XX", "tool": t}
            for i, t in enumerate(tools)]


DIST = _proc(("tool:builtin:code_execution", "tool:builtin:file_write"))  # 具区分性
NODIST = _proc(("tool:builtin:code_execution",))                         # 不具区分性


# ── 具区分性（§2.4 前置定义）──────────────────────────────────────────────
def test_discriminating():
    assert is_discriminating(DIST) is True
    assert is_discriminating(NODIST) is False
    # JSON 字符串（asyncpg JSONB）也要认
    assert is_discriminating(json.dumps(NODIST)) is False
    assert is_discriminating(json.dumps(DIST)) is True
    # 空/异常输入
    assert is_discriminating([]) is False
    assert is_discriminating(None) is False
    assert is_discriminating("not json") is False


def test_discriminating_mcp_tool_counts():
    """MCP 工具 ≠ code_execution → 具区分性（指纹里归 mcp:* 仍有信息）。"""
    p = [{"tool": "tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials"}]
    assert is_discriminating(p) is True


# ── three_way_classify ────────────────────────────────────────────────────
def _c(cid=1, fp="aaaaaaaa", proc=None, cos=0.9):
    return Candidate(id=cid, tool_fingerprint=fp,
                     procedure=proc if proc is not None else DIST, cos=cos)


def test_merge_normal_both_discriminating():
    d = three_way_classify(fingerprint="aaaaaaaa", procedure=DIST,
                           candidates=[_c(cos=0.88)])
    assert d.action == "merge" and d.target_id == 1
    assert d.threshold == MERGE_THRESHOLD and d.tightened is False


def test_merge_just_below_threshold_is_new():
    d = three_way_classify(fingerprint="aaaaaaaa", procedure=DIST,
                           candidates=[_c(cos=0.8799)])
    assert d.action == "new"


def test_merge_tightened_when_any_side_not_discriminating():
    """任一方不具区分性 → 走 0.92 收紧档。"""
    d = three_way_classify(fingerprint="aaaaaaaa", procedure=NODIST,
                           candidates=[_c(proc=DIST, cos=0.92)])
    assert d.action == "merge" and d.tightened is True
    assert d.threshold == MERGE_THRESHOLD_TIGHT


def test_a11_tight_band_088_092_not_merged():
    """A11：仅用 code_execution 两条，cos 0.88–0.92 → 不得合并。"""
    for cos in (0.88, 0.90, 0.9199):
        d = three_way_classify(fingerprint="aaaaaaaa", procedure=NODIST,
                               candidates=[_c(proc=NODIST, cos=cos)])
        assert d.action == "new", cos
        assert not d.is_merge
    # 0.92 才 merge
    d = three_way_classify(fingerprint="aaaaaaaa", procedure=NODIST,
                           candidates=[_c(proc=NODIST, cos=0.92)])
    assert d.action == "merge" and d.tightened is True


def test_a11_one_side_not_discriminating_also_tight():
    d = three_way_classify(fingerprint="aaaaaaaa", procedure=DIST,
                           candidates=[_c(proc=NODIST, cos=0.90)])
    assert d.action == "new"


def test_divergence_fp_different_cos_085():
    d = three_way_classify(fingerprint="bbbbbbbb", procedure=DIST,
                           candidates=[_c(fp="aaaaaaaa", cos=0.85)])
    assert d.action == "divergence" and d.target_id == 1
    assert d.threshold == DIVERGENCE_THRESHOLD


def test_divergence_below_threshold_is_new():
    d = three_way_classify(fingerprint="bbbbbbbb", procedure=DIST,
                           candidates=[_c(fp="aaaaaaaa", cos=0.8499)])
    assert d.action == "new"


def test_both_fp_none_is_new_not_divergence():
    d = three_way_classify(fingerprint=None, procedure=DIST,
                           candidates=[_c(fp=None, cos=0.95)])
    assert d.action == "new"


def test_first_matching_candidate_wins_in_cos_order():
    """候选按 cos 降序：第一条不满足 → 看下一条。"""
    cands = [
        _c(cid=1, fp="aaaaaaaa", cos=0.86),                    # 同 fp <0.88 → 不满足
        _c(cid=2, fp="bbbbbbbb", cos=0.85),                    # fp 不等 ≥0.85 → divergence
        _c(cid=3, fp="aaaaaaaa", cos=0.95),
    ]
    d = three_way_classify(fingerprint="aaaaaaaa", procedure=DIST, candidates=cands)
    assert d.action == "divergence" and d.target_id == 2


def test_candidates_without_cos_skipped():
    d = three_way_classify(
        fingerprint="aaaaaaaa", procedure=DIST,
        candidates=[_c(cos=None), _c(cid=2, cos=0.90)],
    )
    assert d.action == "merge" and d.target_id == 2


def test_no_candidates_is_new():
    assert three_way_classify(fingerprint="aaaaaaaa", procedure=DIST, candidates=[]).action == "new"


# ── 降级：纯指纹（§2.3）─────────────────────────────────────────────────
def test_fingerprint_only_merge_when_both_discriminating():
    d = fingerprint_only_classify(
        fingerprint="aaaaaaaa", procedure=DIST,
        candidates=[_c(cos=None)],
    )
    assert d.action == "merge" and d.target_id == 1
    assert d.cos is None


def test_fingerprint_only_no_merge_when_not_discriminating():
    """不具区分性时 fp 恒同，merge 会大量误并 → new。"""
    d = fingerprint_only_classify(
        fingerprint="aaaaaaaa", procedure=NODIST,
        candidates=[_c(proc=NODIST, cos=None)],
    )
    assert d.action == "new"


def test_fingerprint_only_no_fp_is_new():
    d = fingerprint_only_classify(fingerprint=None, procedure=DIST,
                                  candidates=[_c(cos=None)])
    assert d.action == "new"


def test_fingerprint_only_never_divergence():
    d = fingerprint_only_classify(
        fingerprint="bbbbbbbb", procedure=DIST,
        candidates=[_c(fp="aaaaaaaa", cos=None)],
    )
    assert d.action == "new"  # 无 cos，不产生 divergence


# ── gate_novelty：候选检索（fake conn）───────────────────────────────────
class FakeConn:
    """记录 SQL，返回预置行。"""

    def __init__(self, vec_rows=None, fp_rows=None, fail_vec=False,
                 row=None, executed=None):
        self.vec_rows = vec_rows or []
        self.fp_rows = fp_rows or []
        self.fail_vec = fail_vec
        self.row = row
        self.executed = executed if executed is not None else []
        self.sqls: list[str] = []

    async def fetch(self, sql, *args):
        self.sqls.append(sql)
        if "vec <=>" in sql:
            if self.fail_vec:
                raise RuntimeError("vec query boom")
            return self.vec_rows
        return self.fp_rows

    async def fetchrow(self, sql, *args):
        self.sqls.append(sql)
        return self.row

    async def execute(self, sql, *args):
        self.sqls.append(sql)
        self.executed.append((sql, args))
        return "UPDATE 1"


def _row(cid=1, fp="aaaaaaaa", proc=None, cos=0.9):
    return {
        "id": cid, "tool_fingerprint": fp,
        "procedure": json.dumps(proc if proc is not None else DIST),
        "legacy": False, "cos": cos,
    }


def test_gate_novelty_uses_vec_path():
    conn = FakeConn(vec_rows=[_row(cos=0.9)])
    d = asyncio.run(gate_novelty(
        conn, family="doc_edit", scene="office", vec=[0.1] * 1024,
        vec_model="m", tool_fingerprint="aaaaaaaa", procedure=DIST))
    assert d.action == "merge" and d.target_id == 1
    assert any("vec <=>" in s for s in conn.sqls)
    assert not any("tool_fingerprint = $3" in s for s in conn.sqls)


def test_gate_novelty_sql_excludes_legacy_and_self():
    """A14：legacy 不得作候选；exclude_id 排除自身。"""
    conn = FakeConn(vec_rows=[])
    asyncio.run(gate_novelty(
        conn, family="doc_edit", scene="office", vec=[0.1] * 1024,
        vec_model="m", tool_fingerprint="aaaaaaaa", procedure=DIST, exclude_id=7))
    vec_sql = conn.sqls[0]
    assert "NOT legacy" in vec_sql and "id <> $5" in vec_sql
    # 传参含 exclude_id
    # （FakeConn 未记录 args，这里只确认 SQL 形态）


def test_gate_novelty_degrades_without_vec():
    conn = FakeConn(fp_rows=[_row(cos=None)])
    d = asyncio.run(gate_novelty(
        conn, family="doc_edit", scene="office", vec=None,
        vec_model="m", tool_fingerprint="aaaaaaaa", procedure=DIST))
    assert d.action == "merge" and d.cos is None
    assert any("tool_fingerprint = $3" in s for s in conn.sqls)


def test_gate_novelty_degrades_on_vec_error():
    conn = FakeConn(fail_vec=True, fp_rows=[_row(cos=None)])
    d = asyncio.run(gate_novelty(
        conn, family="doc_edit", scene="office", vec=[0.1] * 1024,
        vec_model="m", tool_fingerprint="aaaaaaaa", procedure=DIST))
    assert d.action == "merge"
    assert any("tool_fingerprint = $3" in s for s in conn.sqls)


def test_gate_novelty_empty_vec_candidates_degrades():
    conn = FakeConn(vec_rows=[], fp_rows=[])
    d = asyncio.run(gate_novelty(
        conn, family="doc_edit", scene="office", vec=[0.1] * 1024,
        vec_model="m", tool_fingerprint="aaaaaaaa", procedure=DIST))
    assert d.action == "new"


# ── apply_merge（§2.4 动作）──────────────────────────────────────────────
def test_apply_merge_increments_and_updates_more_detailed_procedure():
    executed = []
    conn = FakeConn(row={"procedure": json.dumps(NODIST), "sample_count": 2},
                    executed=executed)
    res = asyncio.run(apply_merge(conn, target_id=5, new_procedure=DIST))
    assert res["sample_count"] == 3
    assert res["procedure_updated"] is True
    assert "importance" in res
    assert any("sample_count = $2" in s for s, _ in executed)
    assert any("procedure = $3::jsonb" in s for s, _ in executed)


def test_apply_merge_keeps_existing_when_new_less_detailed():
    executed = []
    conn = FakeConn(row={"procedure": json.dumps(DIST), "sample_count": 1},
                    executed=executed)
    res = asyncio.run(apply_merge(conn, target_id=5, new_procedure=NODIST))
    assert res["sample_count"] == 2
    assert res["procedure_updated"] is False
    assert not any("procedure = $3::jsonb" in s for s, _ in executed)


def test_apply_merge_missing_target_raises():
    conn = FakeConn(row=None)
    with pytest.raises(ValueError):
        asyncio.run(apply_merge(conn, target_id=999, new_procedure=DIST))


# ── 阈值常量方向（§2.4）──────────────────────────────────────────────────
def test_threshold_ordering_merge_stricter_than_divergence():
    assert MERGE_THRESHOLD_TIGHT > MERGE_THRESHOLD > DIVERGENCE_THRESHOLD
    assert (MERGE_THRESHOLD, MERGE_THRESHOLD_TIGHT, DIVERGENCE_THRESHOLD) == (0.88, 0.92, 0.85)
