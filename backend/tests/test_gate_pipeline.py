"""GatePipeline 单元测试（M3 收尾，2026-12-15）。

覆盖：门一/门二 拒绝 drop、门三 merge/divergence/add、注入 short-circuit、
异常不抛、字段载荷齐全。
"""
from __future__ import annotations

import asyncio
import json

from private_agent.skills.gate_pipeline import (
    GatePipeline,
    LessonDraft,
)
from private_agent.skills.gates import Counterfactual
from private_agent.skills.signature import clear_family_cache, compute_fingerprint

DIST = [
    {"order": 1, "action": "先读取原文然后核对数据", "tool": "tool:builtin:file_read",
     "args_hint": "path=D:/x/a.pdf", "check": "读到非空内容"},
    {"order": 2, "action": "用代码执行计算结果并输出验收", "tool": "tool:builtin:code_execution",
     "args_hint": "expr=1+1", "check": "输出非空"},
]

CF = {
    "without": "若无此经验，下次我会直接给结论，不先读原文核对。",
    "correct": "但正确做法是先用 file_read 读原文，再用 code_execution 算 503 退避。",
}


async def _fake_llm(prompt: str) -> str:
    if "反事实判定器" in prompt:
        return json.dumps(CF, ensure_ascii=False)
    if "归入一个任务族" in prompt:
        return json.dumps({"family": "doc_edit"})
    return ""


async def _fake_embed(text: str):
    return [0.1] * 1024


class FakeConn:
    def __init__(self, vec_rows=None, fp_rows=None):
        self.vec_rows = vec_rows or []
        self.fp_rows = fp_rows or []
        self.sqls = []

    async def fetch(self, sql, *args):
        self.sqls.append(sql)
        if "vec <=>" in sql:
            return self.vec_rows
        return self.fp_rows


def _draft(**kw):
    base = dict(
        task_summary="读原文核对数据后给结论",
        lesson_content="先 file_read 读原文，再用 code_execution 计算。",
        lesson_type="success",
        scene="office",
        family=None,
        procedure=DIST,
        counterfactual=None,
        tool_refs=["file_read", "code_execution"],
        tool_calls=[],
    )
    base.update(kw)
    return LessonDraft(**base)


def _pipe(**kw):
    kw.setdefault("llm_call", _fake_llm)
    kw.setdefault("embed_fn", _fake_embed)
    kw.setdefault("cfg", {})
    kw.setdefault("vec_model", "m")
    return GatePipeline(**kw)


def _row(cid=7, fp=None, proc=DIST, cos=0.9):
    return {"id": cid, "tool_fingerprint": fp,
            "procedure": json.dumps(proc, ensure_ascii=False),
            "legacy": False, "cos": cos}


# ── add / merge / divergence ─────────────────────────────────────────────
def test_add_when_no_candidates():
    d = asyncio.run(_pipe().check(_draft(), conn=FakeConn()))
    assert d.action == "add"
    assert d.family == "doc_edit"
    assert d.counterfactual == {"without": CF["without"], "correct": CF["correct"]}
    assert d.fingerprint == compute_fingerprint(["file_read", "code_execution"])
    assert len(d.vec) == 1024 and d.vec_model == "m"
    assert d.failed_gate is None
    assert d.input_kind == "text" and d.output_kind == "answer"


def test_merge_when_same_fp_and_high_cos():
    fp = compute_fingerprint(["file_read", "code_execution"])
    conn = FakeConn(vec_rows=[_row(fp=fp, cos=0.9)])
    d = asyncio.run(_pipe().check(_draft(), conn=conn))
    assert d.action == "merge" and d.target_id == 7
    assert d.threshold == 0.88 and d.tightened is False


def test_divergence_when_fp_diff_and_cos_high():
    conn = FakeConn(vec_rows=[_row(fp="bbbbbbbb", cos=0.9)])
    d = asyncio.run(_pipe().check(_draft(), conn=conn))
    assert d.action == "divergence" and d.target_id == 7


def test_new_when_low_cos():
    fp = compute_fingerprint(["file_read", "code_execution"])
    conn = FakeConn(vec_rows=[_row(fp=fp, cos=0.5)])
    d = asyncio.run(_pipe().check(_draft(), conn=conn))
    assert d.action == "add"


# ── 门一拒绝 ─────────────────────────────────────────────────────────────
def test_gate1_missing_counterfactual_drops():
    d = asyncio.run(_pipe().check(
        _draft(counterfactual={"without": "", "correct": ""}), conn=FakeConn()))
    assert d.action == "drop" and d.failed_gate == 1
    assert d.code == "counterfactual_missing"


def test_gate1_unparsable_when_llm_gives_nothing():
    async def bad(prompt):
        return "no json"

    d = asyncio.run(_pipe(llm_call=bad).check(_draft(), conn=FakeConn()))
    assert d.action == "drop" and d.failed_gate == 1
    assert d.code == "counterfactual_unparsable"


def test_gate1_accepts_counterfactual_object():
    d = asyncio.run(_pipe().check(
        _draft(counterfactual=Counterfactual(**CF)), conn=FakeConn()))
    assert d.action == "add"


# ── 门二拒绝 ─────────────────────────────────────────────────────────────
def test_gate2_fail_drops():
    d = asyncio.run(_pipe().check(_draft(procedure=[]), conn=FakeConn()))
    assert d.action == "drop" and d.failed_gate == 2
    assert d.code == "executability"


def test_gate2_fail_does_not_embed():
    calls = {"embed": 0}

    async def embed(t):
        calls["embed"] += 1
        return [0.1] * 1024

    d = asyncio.run(_pipe(embed_fn=embed).check(
        _draft(procedure=[]), conn=FakeConn()))
    assert d.action == "drop" and calls["embed"] == 0


# ── 注入 short-circuit ───────────────────────────────────────────────────
def test_family_provided_skips_classify_llm():
    calls = {"n": 0}

    async def llm(prompt):
        calls["n"] += 1
        if "反事实判定器" in prompt:
            return json.dumps(CF, ensure_ascii=False)
        return ""

    d = asyncio.run(_pipe(llm_call=llm).check(
        _draft(family="data_derive"), conn=FakeConn()))
    assert d.action == "add" and d.family == "data_derive"
    assert calls["n"] == 1


def test_counterfactual_provided_skips_generate_llm():
    clear_family_cache()   # classify_family 有模块级缓存，避免被前序测试污染
    calls = {"n": 0}

    async def llm(prompt):
        calls["n"] += 1
        return json.dumps({"family": "doc_edit"})

    d = asyncio.run(_pipe(llm_call=llm).check(
        _draft(counterfactual=CF), conn=FakeConn()))
    assert d.action == "add"
    assert calls["n"] == 1


# ── 异常不抛 ─────────────────────────────────────────────────────────────
def test_exception_returns_drop_not_raise():
    async def bad_embed(t):
        raise RuntimeError("boom")

    d = asyncio.run(_pipe(embed_fn=bad_embed).check(_draft(), conn=FakeConn()))
    assert d.action == "drop" and d.code == "pipeline_error"


# ── warnings 透传 ────────────────────────────────────────────────────────
def test_warnings_propagate():
    proc = [
        {"order": 1, "action": "先读取原文然后核对数据", "tool": "tool:builtin:file_read"},
        {"order": 2, "action": "用代码执行计算结果并输出验收",
         "tool": "tool:builtin:code_execution"},
    ]
    d = asyncio.run(_pipe().check(
        _draft(procedure=proc, family="doc_edit", counterfactual=CF),
        conn=FakeConn()))
    assert d.action == "add"
    assert len(d.warnings) >= 2
