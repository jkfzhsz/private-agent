"""M5 检索端使用严格（A8）单元测试（2026-12-15）。

覆盖：format_lessons 对未解析步骤标注「当前不可用」、resolver=None 兼容、
_mk_resolver 的各类拒绝码与 unresolved 收集。
"""
from __future__ import annotations

from private_agent.core.capability_ref import parse_ref
from private_agent.core.capability_registry import Resolution
from private_agent.skills.evolution_repo import SkillLesson
from private_agent.tools.builtins.search_lessons import (
    _mk_resolver,
    format_lessons,
)

PROC = [
    {"order": 1, "action": "清空代理变量后直连下载文件",
     "tool": "tool:builtin:code_execution", "args_hint": "env", "check": "读到文件"},
    {"order": 2, "action": "查询行情并计算盈亏结果",
     "tool": "tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials",
     "args_hint": "code=600519", "check": "有返回"},
]


def _lesson(proc=PROC):
    return SkillLesson(
        scope="office", task_summary="下载失败排查", lesson_type="success",
        lesson_content="清代理重试", family="env_ops", procedure=list(proc),
        similarity=0.7,
    )


class FakeReg:
    def __init__(self, ok_map):
        self.ok_map = ok_map

    def resolve(self, ref):
        hit = self.ok_map.get(ref.raw)
        if hit is True:
            return Resolution(ref, True, "resolved")
        if hit is False:
            return Resolution(ref, False, "mcp_unconfigured", "not configured")
        if isinstance(hit, str):
            return Resolution(ref, False, hit, "x")
        return Resolution(ref, True, "resolved")


# ── format_lessons ──────────────────────────────────────────────────────
def test_no_resolver_keeps_old_output():
    out = format_lessons([_lesson()], "向量")
    assert "当前不可用" not in out
    assert "工具=code_execution" in out and "工具=hexin-ifind-ds-stock-mcp/get_stock_financials" in out


def test_resolver_marks_only_unresolved_step():
    unresolved = []
    reg = FakeReg({
        "tool:builtin:code_execution": True,
        "tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials": False,
    })
    out = format_lessons([_lesson()], "向量", resolver=_mk_resolver(reg, unresolved))
    assert "⚠️当前不可用（mcp_unconfigured）" in out
    # 可用的步骤不标注
    assert "工具=code_execution ⚠" not in out
    assert unresolved == [("tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials",
                           "mcp_unconfigured")]


def test_resolver_all_ok_no_warning():
    reg = FakeReg({"tool:builtin:code_execution": True,
                   "tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials": True})
    out = format_lessons([_lesson()], "向量", resolver=_mk_resolver(reg))
    assert "当前不可用" not in out


def test_step_without_tool_not_resolved():
    calls = []

    def resolver(t):
        calls.append(t)
        return "should_not_be_used"

    lesson = _lesson([{"order": 1, "action": "只写文字没有工具的步骤", "check": "ok"}])
    out = format_lessons([lesson], "向量", resolver=resolver)
    assert calls == [] and "当前不可用" not in out


def test_legacy_lesson_no_procedure_ok():
    lesson = SkillLesson(scope="office", task_summary="x", lesson_type="success",
                         lesson_content="正文", legacy=True)
    out = format_lessons([lesson], "向量", resolver=lambda t: "boom")
    assert "legacy" in out and "当前不可用" not in out


# ── _mk_resolver ────────────────────────────────────────────────────────
def test_resolver_codes():
    reg = FakeReg({
        "tool:builtin:code_execution": True,
        "tool:mcp:hexin-ifind-ds-quote/get_stock_financials": False,
    })
    r = _mk_resolver(reg)
    assert r("tool:builtin:code_execution") is None
    assert r("tool:mcp:hexin-ifind-ds-quote/get_stock_financials") == "mcp_unconfigured"
    # 语法非法
    assert r("get_stock_financials") == "bare_name"
    # 空
    assert r("") is None and r(None) is None


def test_resolver_unverified_reported():
    reg = FakeReg({"tool:mcp:mempalace/mempalace_search": "mcp_unverified"})
    r = _mk_resolver(reg)
    assert r("tool:mcp:mempalace/mempalace_search") == "mcp_unverified"


def test_resolver_collects_unresolved():
    unresolved: list = []
    reg = FakeReg({"tool:builtin:nope": "builtin_unknown"})
    r = _mk_resolver(reg, unresolved)
    r("tool:builtin:nope")
    r("bad ref!!")
    r("tool:builtin:code_execution")  # ok（默认 resolved）
    assert unresolved == [("tool:builtin:nope", "builtin_unknown"),
                          ("bad ref!!", "bare_name")]


def test_format_lessons_does_not_raise_on_bad_step():
    lesson = _lesson([{"order": 1, "action": "x", "tool": "tool:builtin:code_execution"},
                      "not-a-dict"])
    out = format_lessons([lesson], "向量", resolver=lambda t: None)
    assert "经验 1" in out
