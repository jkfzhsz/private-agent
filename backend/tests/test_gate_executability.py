"""门二（可执行门）单元测试（M3-门二，2026-12-15）。

覆盖 spec §2.2 六条校验、A3（拦幻觉内置名）、宽松写入（MCP 未装配）、
60% 占比边界、args_hint/check 缺失只告警。
"""
from __future__ import annotations

import pytest

from private_agent.core.capability_ref import parse_ref
from private_agent.core.capability_registry import Resolution
from private_agent.skills.gates import (
    MIN_ACTION_LEN,
    MIN_EXEC_RATIO,
    gate_executability,
)

LOCAL = {"code_execution", "file_read", "file_write", "memory_save"}


def _step(order=1, action="做一件足够长的事情", tool="tool:builtin:code_execution",
          args_hint="hint", check="checked"):
    s = {"order": order, "action": action}
    if tool is not None:
        s["tool"] = tool
    if args_hint is not None:
        s["args_hint"] = args_hint
    if check is not None:
        s["check"] = check
    return s


def _run(proc, **kw):
    kw.setdefault("local_tool_names", LOCAL)
    return gate_executability(proc, **kw)


# ── 正常通过 ──────────────────────────────────────────────────────────────
def test_minimal_passing():
    r = _run([_step(1)])
    assert r.passed and not r.failures


def test_two_steps_passing_no_warnings():
    r = _run([_step(1), _step(2)])
    assert r.passed and not r.warnings


def test_json_string_procedure_accepted():
    import json
    r = _run(json.dumps([_step(1)]))
    assert r.passed


# ── 第 1 条：非空 ─────────────────────────────────────────────────────────
def test_empty_procedure_fails():
    assert not _run([]).passed
    assert not _run(None).passed
    assert not _run("not a list").passed


def test_non_dict_elements_fail():
    r = _run([_step(1), "garbage"])
    assert not r.passed


# ── 第 2 条：action 长度 ──────────────────────────────────────────────────
def test_short_action_fails():
    r = _run([_step(1, action="处理数据")])   # 4 字
    assert not r.passed
    assert any("action 过短" in f for f in r.failures)


def test_action_exactly_8_chars_passes():
    r = _run([_step(1, action="12345678")])
    assert r.passed


def test_action_whitespace_trimmed():
    r = _run([_step(1, action="   abc   ")])
    assert not r.passed


# ── 第 3 条：tool 校验（分轨）─────────────────────────────────────────────
def test_no_tool_anywhere_fails():
    r = _run([_step(1, tool=None), _step(2, tool=None)])
    assert not r.passed
    assert any("无任何步骤含合法 tool" in f for f in r.failures)


def test_builtin_exists_passes():
    assert _run([_step(1, tool="tool:builtin:file_write")]).passed


def test_builtin_unknown_fails_a3():
    """A3：幻觉内置工具名必须被门二拦住。"""
    r = _run([_step(1, tool="tool:builtin:no_such_tool")])
    assert not r.passed
    assert any("内置工具不存在" in f for f in r.failures)


def test_bare_tool_name_fails():
    r = _run([_step(1, tool="code_execution")])
    assert not r.passed
    assert any("非法 ref" in f for f in r.failures)


def test_mcp_unconfigured_passes_loose_write():
    """A7：MCP 未装配（无 live 名单）→ 仅校验语法，宽松通过。"""
    r = _run([_step(1, tool="tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials")])
    assert r.passed


def test_mcp_bad_syntax_fails():
    r = _run([_step(1, tool="tool:mcp:no-slash")])
    assert not r.passed
    assert any("非法 ref" in f for f in r.failures)


def test_skill_and_lesson_syntax_only():
    assert _run([_step(1, tool="skill:docx")]).passed
    assert _run([_step(1, tool="lesson:317")]).passed


def test_one_valid_tool_among_bad_still_reports_bad_step():
    r = _run([
        _step(1, tool="tool:builtin:no_such_tool", check="c"),
        _step(2, tool="tool:builtin:file_write"),
    ])
    assert not r.passed
    assert any("第 1 步" in f and "不存在" in f for f in r.failures)


# ── 第 4 条：order 连续从 1 开始 ─────────────────────────────────────────
@pytest.mark.parametrize("orders", [
    [1, 3], [2, 3], [1, 1], [0, 1], ["1", "2"], [1],
])
def test_order_continuous_from_one(orders):
    proc = [_step(2 if False else o) for o in orders] if orders == [1] else [
        _step(o) for o in orders]
    if orders == [1]:
        proc = [_step(1), _step(1)]  # duplicate
    r = _run(proc)
    assert not r.passed
    assert any("order" in f for f in r.failures)


def test_order_unsorted_but_complete_passes():
    """列表顺序乱但 order 连续 1..n → 按规则可通过（判定看 order 集合）。"""
    r = _run([_step(2), _step(1)])
    assert r.passed


# ── 第 5 条：占比 ≥ 60% ──────────────────────────────────────────────────
def test_ratio_60_boundary_pass():
    # 5 步中 3 步含 tool/check = 60% → 通过
    proc = [
        _step(1, tool="tool:builtin:code_execution", check=None),
        _step(2, tool=None, check=None),
        _step(3, tool="tool:builtin:file_read", check=None),
        _step(4, tool=None, check=None),
        _step(5, tool="tool:builtin:file_write", check=None),
    ]
    assert _run(proc).passed


def test_ratio_below_60_fails():
    # 2 步中 1 步 = 50% → 失败
    proc = [
        _step(1, tool="tool:builtin:code_execution", check=None),
        _step(2, tool=None, check=None),
    ]
    r = _run(proc)
    assert not r.passed
    assert any("占比" in f for f in r.failures)


def test_check_counts_as_exec():
    """只有 check 没 tool 也算可执行/可验证（第 5 条措辞：含 tool 或 check）。"""
    proc = [
        _step(1, tool=None, check="校验通过", action="这是一步有校验的操作"),
        _step(2, tool="tool:builtin:code_execution", check=None),
    ]
    assert _run(proc).passed


# ── 第 6 条：第 1 步必须含 tool/check ────────────────────────────────────
def test_first_step_without_exec_fails():
    proc = [
        _step(1, tool=None, check=None),
        _step(2, tool="tool:builtin:code_execution"),
    ]
    # ratio=1/2=50% 也失败，但首步失败必须也在
    r = _run(proc)
    assert not r.passed
    assert any("第 1 步" in f and ("缺 tool/check" in f or "首步" in f) for f in r.failures)


def test_first_step_check_only_ok():
    proc = [
        _step(1, tool="tool:builtin:code_execution", check="核对结果非空"),
    ]
    assert _run(proc).passed


# ── 告警不拒绝 ────────────────────────────────────────────────────────────
def test_missing_args_hint_and_check_warn_only():
    proc = [_step(1, tool="tool:builtin:code_execution", args_hint=None, check=None)]
    r = _run(proc)
    assert r.passed
    assert any("缺 args_hint" in w for w in r.warnings)
    assert any("缺 check" in w for w in r.warnings)


# ── registry 接入：MCP 可连时严格 ─────────────────────────────────────────
class FakeReg:
    def __init__(self, mapping):
        self.mapping = mapping

    def resolve(self, ref):
        return self.mapping.get(ref.raw, Resolution(ref, True, "resolved"))


def test_registry_mcp_tool_unknown_fails():
    """server 可连（有 live 名单）且工具名不在其中 → 门二拒绝（拦编造 MCP 工具名）。"""
    ref = "tool:mcp:mempalace/kg_query"
    reg = FakeReg({ref: Resolution(parse_ref(ref), False, "mcp_tool_unknown", "x")})
    r = gate_executability([_step(1, tool=ref)], registry=reg)
    assert not r.passed
    assert any("MCP 工具不存在" in f for f in r.failures)


def test_registry_mcp_unverified_passes_loose():
    ref = "tool:mcp:mempalace/mempalace_search"
    reg = FakeReg({ref: Resolution(parse_ref(ref), False, "mcp_unverified", "x")})
    r = gate_executability([_step(1, tool=ref)], registry=reg)
    assert r.passed


def test_registry_builtin_unknown_fails():
    ref = "tool:builtin:no_such_tool"
    reg = FakeReg({ref: Resolution(parse_ref(ref), False, "builtin_unknown", "x")})
    r = gate_executability([_step(1, tool=ref)], registry=reg)
    assert not r.passed


# ── 常量 ──────────────────────────────────────────────────────────────────
def test_constants_match_spec():
    assert MIN_ACTION_LEN == 8 and MIN_EXEC_RATIO == 0.60
