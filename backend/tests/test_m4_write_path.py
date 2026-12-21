"""M4 写入链路单元测试（2026-12-15）。

覆盖：ReflectionEngine 新字段解析、EvolutionRepo.add 写新列（含 vector 字面量）、
ReactLoop._persist_gated_lesson 的 drop/add/merge 决策分派。
"""
from __future__ import annotations

import asyncio
import json
import logging

from private_agent.core.reflection import ReflectionEngine, ReflectionResult
from private_agent.core.react_loop import ReactLoop
from private_agent.skills.evolution_repo import EvolutionRepo, SkillLesson
from private_agent.skills.gate_pipeline import GateDecision


# ── ReflectionEngine 解析 ───────────────────────────────────────────────
PROC = [
    {"order": 1, "action": "用 file_read 读原文并核对", "tool": "tool:builtin:file_read",
     "args_hint": "path=x", "check": "读到内容"},
]
CF = {"without": "若无此经验下次我会直接给结论", "correct": "但正确做法是先 file_read 读原文"}


def test_parse_reflection_with_procedure_and_cf():
    payload = {
        "lesson_type": "success",
        "task_summary": "读原文后给结论",
        "lesson_content": "先读再答",
        "importance": 0.6,
        "procedure": PROC,
        "counterfactual": CF,
    }
    r = ReflectionEngine._parse_reflection_response(
        json.dumps(payload, ensure_ascii=False), "office", "domain_skill")
    assert r is not None
    assert r.procedure == PROC
    assert r.counterfactual == CF


def test_parse_reflection_old_payload_without_new_fields():
    payload = {"lesson_type": "success", "task_summary": "x",
               "lesson_content": "y", "importance": 0.5}
    r = ReflectionEngine._parse_reflection_response(json.dumps(payload), "office", "domain_skill")
    assert r is not None
    assert r.procedure == [] and r.counterfactual is None


def test_parse_reflection_bad_types_fall_back():
    payload = {"task_summary": "x", "lesson_content": "y",
               "procedure": "not-a-list", "counterfactual": "not-a-dict"}
    r = ReflectionEngine._parse_reflection_response(json.dumps(payload), "office", "domain_skill")
    assert r is not None and r.procedure == [] and r.counterfactual is None


def test_prompts_require_ref_and_counterfactual():
    from private_agent.core import reflection as rf

    for tpl in (rf.DOMAIN_REFLECTION_PROMPT_TEMPLATE,
                rf.PROJECT_EVOLUTION_REFLECTION_PROMPT_TEMPLATE):
        assert "procedure" in tpl and "counterfactual" in tpl
        assert "tool:builtin:" in tpl and "绝不写裸工具名" in tpl
        assert "没有可复用信息量" in tpl


# ── EvolutionRepo.add 写新列 ─────────────────────────────────────────────
class AddConn:
    def __init__(self):
        self.sql = ""
        self.args = ()

    async def fetchrow(self, sql, *args):
        self.sql, self.args = sql, args
        return {"id": 42}


def test_evolution_repo_add_writes_new_columns():
    conn = AddConn()
    repo = EvolutionRepo(conn)
    lesson = SkillLesson(
        scope="office", task_summary="t", lesson_type="success",
        lesson_content="c", lesson_category="domain_skill",
        importance=0.5, family="doc_edit", tool_fingerprint="abcd1234",
        procedure=PROC, counterfactual=CF, input_kind="text", output_kind="docx",
        vec=[0.1, 0.2, 0.3], vec_model="BAAI/bge-small-zh-v1.5",
        divergence_of=7,
    )
    asyncio.run(repo.add(lesson))
    assert "family" in conn.sql and "vec_model" in conn.sql and "divergence_of" in conn.sql
    assert "$16::text::vector" in conn.sql
    # 参数顺序核对（0-based）
    args = conn.args
    assert args[9] == "doc_edit"            # family
    assert args[10] == "text" and args[11] == "docx"
    assert args[12] == "abcd1234"
    assert json.loads(args[13]) == PROC
    assert json.loads(args[14]) == CF
    assert args[15] == "[0.100000,0.200000,0.300000]"   # vec 字面量
    assert args[16] == "BAAI/bge-small-zh-v1.5"
    assert args[17] == 7
    assert args[18] is False               # legacy


# ── _persist_gated_lesson 分派 ────────────────────────────────────────────
class FakeRepo:
    def __init__(self):
        self.added = []

    async def add(self, lesson):
        self.added.append(lesson)
        return 99


class FakePipe:
    def __init__(self, decision):
        self.decision = decision
        self.drafts = []

    async def check(self, draft, *, conn):
        self.drafts.append(draft)
        return self.decision


def _result():
    return ReflectionResult(
        scope="office", task_summary="读原文后给结论", lesson_type="success",
        lesson_content="先读再答", lesson_category="domain_skill",
        tool_chain=["file_read"], importance=0.5,
        procedure=PROC, counterfactual=CF)


def _loop(decision, conn=None):
    loop = ReactLoop.__new__(ReactLoop)
    loop._gate_pipeline = FakePipe(decision)
    loop._conn = conn
    loop._session_id = 5
    loop._turn = 2
    loop._logger = logging.getLogger("test")
    loop._evolution_repo = FakeRepo()
    events = []

    async def _emit(event_type, *, payload=None, persist=True):
        events.append((event_type, payload, persist))

    loop._emit_event = _emit
    return loop, events


def _dec(action, **kw):
    return GateDecision(action=action, **kw)


def test_drop_emits_gate_rejected_and_no_add():
    loop, events = _loop(_dec("drop", failed_gate=1, code="counterfactual_missing",
                              reason="缺少反事实"))
    asyncio.run(loop._persist_gated_lesson(_result()))
    assert loop._evolution_repo.added == []
    assert len(events) == 1
    etype, payload, persist = events[0]
    assert etype == "gate_rejected" and persist is True
    assert payload["gate"] == 1 and payload["reason"] == "counterfactual_missing"
    assert payload["session_id"] == 5 and payload["turn"] == 2
    assert "读原文" in payload["task_summary"]


def test_add_writes_lesson_with_signature_fields():
    dec = _dec("add", family="doc_edit", fingerprint="abcd1234",
               procedure=tuple(PROC), counterfactual=CF,
               input_kind="text", output_kind="docx",
               vec=(0.1, 0.2), vec_model="BAAI/bge-small-zh-v1.5")
    loop, events = _loop(dec)
    asyncio.run(loop._persist_gated_lesson(_result()))
    assert len(loop._evolution_repo.added) == 1
    lesson = loop._evolution_repo.added[0]
    assert lesson.family == "doc_edit"
    assert lesson.procedure == PROC and lesson.counterfactual == CF
    assert lesson.vec == [0.1, 0.2] and lesson.vec_model == "BAAI/bge-small-zh-v1.5"
    assert lesson.divergence_of is None
    assert events == []


def test_divergence_sets_divergence_of():
    dec = _dec("divergence", family="doc_edit", fingerprint="abcd1234",
               procedure=tuple(PROC), counterfactual=CF, target_id=7,
               input_kind="text", output_kind="docx", vec=(0.1,), vec_model="m")
    loop, events = _loop(dec)
    asyncio.run(loop._persist_gated_lesson(_result()))
    lesson = loop._evolution_repo.added[0]
    assert lesson.divergence_of == 7

    # draft 由 result 填充
    d = loop._gate_pipeline.drafts[0]
    assert d.procedure == PROC and d.counterfactual == CF
    assert d.tool_refs == ["file_read"] and d.scene == "office"


class MergeConn:
    def __init__(self):
        self.sqls = []

    async def fetchrow(self, sql, *args):
        self.sqls.append(sql)
        return {"procedure": "[]", "sample_count": 1}

    async def execute(self, sql, *args):
        self.sqls.append(sql)
        return "UPDATE 1"


def test_merge_calls_apply_merge_no_add():
    conn = MergeConn()
    dec = _dec("merge", target_id=7, threshold=0.88, tightened=False,
               procedure=tuple(PROC), family="doc_edit")
    loop, _ = _loop(dec, conn=conn)
    asyncio.run(loop._persist_gated_lesson(_result()))
    assert loop._evolution_repo.added == []
    assert any("sample_count = $2" in s for s in conn.sqls)
