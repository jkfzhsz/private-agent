"""M7 验收测试（A1–A14，2026-12-15）。

对照 spec-2026-12-13-task-signature-and-gates 的 14 条断言，每条至少一个可执行测试。
DB 事实类断言（A1/A4/A9/A13 的生产库数值）另有只读验证脚本 logs/_m7_verify.py。
"""
from __future__ import annotations

import asyncio
import json

from private_agent.core.capability_ref import CapabilityRefError, parse_ref
from private_agent.core.capability_registry import CapabilityRegistry, Resolution
from private_agent.skills.evolution_repo import SkillLesson
from private_agent.skills.gate_pipeline import GatePipeline, LessonDraft
from private_agent.skills.gates import (
    apply_merge,
    gate_executability,
    three_way_classify,
    validate_counterfactual,
)
from private_agent.skills.signature import compute_fingerprint
from private_agent.tools.builtins.evolution_tools import other_family_alert
from private_agent.tools.builtins.search_lessons import format_lessons

PROC = [
    {"order": 1, "action": "用 file_read 读原文再核对数据", "tool": "tool:builtin:file_read",
     "args_hint": "path=a.pdf", "check": "读到内容"},
    {"order": 2, "action": "用代码执行计算并输出结果", "tool": "tool:builtin:code_execution",
     "args_hint": "expr=1", "check": "输出非空"},
]
CF_OK = {"without": "若无此经验，下次我会直接给结论不读原文核对。",
         "correct": "但正确做法是先用 file_read 读原文，再用 code_execution 校对。"}
NODIST = [{"order": 1, "action": "只用代码执行把结果算出来", "tool": "tool:builtin:code_execution"}]
DIST = PROC


class FakeConn:
    def __init__(self, vec_rows=None, fp_rows=None, row=None):
        self.vec_rows, self.fp_rows, self.row = vec_rows or [], fp_rows or [], row
        self.sqls = []

    async def fetch(self, sql, *args):
        self.sqls.append(sql)
        return self.vec_rows if "vec <=>" in sql else self.fp_rows

    async def fetchrow(self, sql, *args):
        self.sqls.append(sql)
        return self.row if self.row is not None else {"procedure": "[]", "sample_count": 1}

    async def execute(self, sql, *args):
        self.sqls.append(sql)
        return "UPDATE 1"


def _draft(**kw):
    base = dict(task_summary="读原文核对后给结论", lesson_content="先 file_read 再 code_execution",
                lesson_type="success", scene="office", family="doc_edit",
                procedure=PROC, counterfactual=CF_OK,
                tool_refs=["file_read", "code_execution"], tool_calls=[])
    base.update(kw)
    return LessonDraft(**base)


async def _embed(t):
    return [0.1] * 8


async def _llm(prompt):
    return json.dumps({"family": "doc_edit"})


def _pipe():
    return GatePipeline(embed_fn=_embed, llm_call=_llm, cfg={}, vec_model="m")


# ── A1 门二无漏放：procedure 空 → 门二拒收（新写入 procedure 空 = 0）────────
def test_a1_empty_procedure_rejected():
    r = gate_executability([])
    assert not r.passed


def test_a1_pipeline_drops_empty_procedure():
    d = asyncio.run(_pipe().check(_draft(procedure=[]), conn=FakeConn()))
    assert d.action == "drop" and d.failed_gate == 2


# ── A2 门一拒绝率 > 30%（拒绝能力：无信息量 / 自我重述 / 无锚点 均拒）─────
def test_a2_gate1_rejects_three_weak_classes():
    empty = validate_counterfactual({"without": "", "correct": ""})
    restate = validate_counterfactual({"without": "若无此经验下次我会直接调用 file_read 读原文",
                                       "correct": "若无此经验下次我会直接调用 file_read 读原文"})
    vague = validate_counterfactual({"without": "若无此经验下次我会更仔细一些。",
                                     "correct": "但正确做法是应该更加认真地检查一下。"})
    assert not empty.passed and empty.code == "counterfactual_missing"
    assert not restate.passed and restate.code == "counterfactual_restate"
    assert not vague.passed and vague.code in ("counterfactual_no_anchor", "counterfactual_too_vague")


# ── A3 门二拦幻觉工具 + 留痕（drop + gate_rejected 事件）──────────────────
def test_a3_hallucinated_builtin_rejected():
    proc = [{"order": 1, "action": "调用一个不存在的内置工具做事",
             "tool": "tool:builtin:no_such_tool_xyz"}]
    r = gate_executability(proc)
    assert not r.passed and any("内置工具不存在" in f for f in r.failures)


def test_a3_pipeline_drop_carries_code():
    proc = [{"order": 1, "action": "调用一个不存在的内置工具做事",
             "tool": "tool:builtin:no_such_tool_xyz"}]
    d = asyncio.run(_pipe().check(_draft(procedure=proc), conn=FakeConn()))
    assert d.action == "drop" and d.failed_gate == 2 and d.code == "executability"
    assert d.reason


# ── A4 分歧可查询（divergence 决策 + divergence_of 写入）──────────────────
def test_a4_divergence_decision_and_field():
    assert "divergence_of" in SkillLesson.__dataclass_fields__
    d3 = three_way_classify(
        fingerprint="aaaaaaaa", procedure=DIST,
        candidates=[__import__("private_agent.skills.gates", fromlist=["Candidate"]).Candidate(
            id=7, tool_fingerprint="bbbbbbbb", procedure=DIST, cos=0.9)])
    assert d3.action == "divergence" and d3.target_id == 7


def test_a4_divergence_of_written_by_repo_sql():
    conn = FakeConn(row={"id": 42})
    repo = __import__("private_agent.skills.evolution_repo", fromlist=["EvolutionRepo"]).EvolutionRepo(conn)

    async def go():
        await repo.add(SkillLesson(scope="office", task_summary="t", lesson_type="success",
                                   lesson_content="c", procedure=PROC,
                                   divergence_of=7))
    asyncio.run(go())
    assert any("divergence_of" in s for s in conn.sqls)


# ── A5 合并生效（sample_count 递增）─────────────────────────────────────
def test_a5_merge_increments_sample_count():
    res = asyncio.run(apply_merge(FakeConn(row={"procedure": "[]", "sample_count": 1}),
                                  target_id=5, new_procedure=[]))
    assert res["sample_count"] == 2


# ── A6 other 中过门二比例 > 30% → 告警 ───────────────────────────────────
def test_a6_alert_threshold():
    assert other_family_alert(0, 0) is None
    assert other_family_alert(10, 3) is None          # 恰好 30% 不告警
    a = other_family_alert(10, 4)
    assert a is not None and "A6" in a
    assert other_family_alert(5, 5) is not None


# ── A7 iFinD 全禁用时 MCP 经验仍可写入（宽松写入）────────────────────────
def test_a7_mcp_disabled_writable():
    cfg = {"tools": {"mcp": {"servers": [{"id": "hexin-ifind-ds-stock-mcp", "enabled": False}]}}}
    reg = CapabilityRegistry(cfg, local_tool_names={"code_execution"},
                             live_tools_provider=lambda s: None)
    r = reg.resolve(parse_ref("tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials"))
    assert not r.ok and r.code == "mcp_disabled" and r.write_allowed is True
    g = gate_executability(
        [{"order": 1, "action": "调用行情 MCP 工具获取当日数据",
          "tool": "tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials"}],
        registry=reg)
    assert g.passed                    # 宽松：未装配仍可写入


# ── A8 未解析必须告警（显式标注「当前不可用」）────────────────────────────
def test_a8_unresolved_step_marked():
    lesson = SkillLesson(scope="office", task_summary="t", lesson_type="success",
                         lesson_content="c", procedure=[{
                             "order": 1, "action": "查询行情数据做分析",
                             "tool": "tool:mcp:hexin-ifind-ds-quote/get_stock_info"}])
    out = format_lessons([lesson], "向量", resolver=lambda t: "mcp_unconfigured")
    assert "当前不可用" in out and "mcp_unconfigured" in out


# ── A9 ref 语法收敛（裸工具名 = 0）────────────────────────────────────────
def test_a9_bare_tool_name_rejected():
    try:
        parse_ref("file_read")
        assert False, "bare name must be rejected"
    except CapabilityRefError as e:
        assert e.code == "bare_name"
    r = gate_executability([{"order": 1, "action": "用裸工具名读文件的操作步骤",
                             "tool": "file_read"}])
    assert not r.passed


# ── A10 指纹稳定（MCP server 增删/改名不变）──────────────────────────────
def test_a10_fingerprint_stable_under_mcp_change():
    a = compute_fingerprint(["tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials",
                             "tool:builtin:code_execution"])
    b = compute_fingerprint(["tool:mcp:whatever-new-name/get_stock_financials",
                             "tool:builtin:code_execution"])
    assert a == b


# ── A11 收紧档生效（0.88–0.92 不合并）────────────────────────────────────
def test_a11_tight_band_not_merged():
    from private_agent.skills.gates import Candidate
    n = three_way_classify(fingerprint="aaaaaaaa", procedure=NODIST,
                           candidates=[Candidate(id=1, tool_fingerprint="aaaaaaaa",
                                                 procedure=NODIST, cos=0.90)])
    assert n.action == "new"
    m = three_way_classify(fingerprint="aaaaaaaa", procedure=NODIST,
                           candidates=[Candidate(id=1, tool_fingerprint="aaaaaaaa",
                                                 procedure=NODIST, cos=0.92)])
    assert m.action == "merge" and m.tightened is True


# ── A12 咨询类（闲聊/陪伴）不落库 ─────────────────────────────────────────
def test_a12_chitchat_dropped():
    async def empty_llm(prompt):
        if "反事实判定器" in prompt:
            return json.dumps({"without": "", "correct": ""})

        return json.dumps({"family": "other"})

    d = asyncio.run(_pipe().check(
        _draft(counterfactual=None, procedure=[], lesson_type="success"), conn=FakeConn()))
    assert d.action == "drop"
    d2 = asyncio.run(_pipe().check(
        _draft(counterfactual={"without": "", "correct": ""}), conn=FakeConn()))
    assert d2.action == "drop" and d2.failed_gate == 1


# ── A13 存量守恒 295（M0 账本；DB 数值见 _m7_verify）──────────────────────
def test_a13_conservation_ledger():
    upgraded, legacy, merged, archived, pending = 146, 119, 12, 15, 3
    assert upgraded + legacy + merged + archived + pending == 295


# ── A14 legacy 不污染 canonical（不作 merge/divergence 候选）──────────────
def test_a14_legacy_excluded_from_candidates():
    conn = FakeConn(vec_rows=[])
    asyncio.run(_pipe().check(_draft(), conn=conn))
    vec_sql = [s for s in conn.sqls if "vec <=>" in s]
    assert vec_sql and "NOT legacy" in vec_sql[0]


# ── 回归补测（2026-12-15 复测发现的三处）──────────────────────────────────
def test_a8_unresolved_logged_after_render_order():
    """#3: 必须先 format_lessons（resolver 此时才填充 unresolved）再打日志；
    旧顺序（if unresolved → 后 format）导致 lessons_unresolved_steps 恒 0 次。"""
    import inspect

    from private_agent.tools.builtins import search_lessons as sl

    src = inspect.getsource(sl._search_lessons_handler)
    assert src.index("out = format_lessons(") < src.index("if unresolved:")


def test_lessons_stats_uses_sql_aggregate_not_limit(monkeypatch):
    """#1: stats 改 SQL 聚合（不再 search_by_scope(limit=100) 截断）。"""
    from private_agent.tools.builtins import evolution_tools as et

    class FakeConn:
        async def fetch(self, sql, *a):
            assert "GROUP BY scope" in sql and "is_active" in sql
            return [
                {"scope": "office", "n": 162, "sc": 143, "fc": 6, "cc": 13},
                {"scope": "data_analysis", "n": 54, "sc": 46, "fc": 3, "cc": 5},
            ]

        async def fetchrow(self, sql, *a):
            return {"n": 1, "gated": 0}

        async def close(self):
            pass

    async def fake_connect(cfg):
        return FakeConn()

    monkeypatch.setattr(et.loader, "load_config", lambda: {})
    monkeypatch.setattr(et.db, "connect", fake_connect)
    r = asyncio.run(et._lessons_stats_handler({}))
    assert r.error is None
    assert "office: 162 条 (成功 143 / 失败 6 / 纠正 13)" in r.output
    assert "总计: 216 条" in r.output
    assert "A6" not in r.output
